# Chapter 02 — Accounts (Phase 3)

Folder: `services/user_service/accounts/`. The User Service is the **only** place that knows who users are and what they may do.

```
accounts/
├── models.py        User table, roles, email normalisation, manager
├── serializers.py   validate input, shape output
├── services.py      business rules (register, change password, change role, activate)
├── permissions.py   "is this caller an admin?"
├── throttling.py    rate limiting that survives a Redis outage
├── views.py         HTTP layer: parse → call service → respond
└── urls.py          URL → view mapping
```

---

## 1. Layered design: views → services → models

```
HTTP request
   │
   ▼
views.py        "What did the client send? Who are they? Which use-case?"
   │  (validated data)
   ▼
services.py     "What are the rules?" (transactions, locks, revocation, errors)
   │
   ▼
models.py       "What is stored, and what must ALWAYS be true?" (constraints)
```

**Why not put the logic in views (or in `serializer.save()`)?**
- **Reuse.** The rule "changing a role revokes tokens" must apply whether the change comes from the API, a management command or a test. If it lives in a view, the other callers skip it.
- **Testability.** You can call `services.change_role(...)` directly in a test, without HTTP.
- **Readability.** Each view is a few lines, and all business rules are in one place.

The rule we follow: **views are thin; services own the rules; the database enforces the invariants.**

---

## 2. The custom User model (`models.py`)

### 2.1 Why a custom user model at all?
Django's built-in `User` has `username`, `first_name`, `last_name`, `is_staff`, `is_superuser`, groups and permissions. We need **email login, a UUID id, a single role and a revocation timestamp**. Django's documentation strongly recommends a custom user model **from the very first migration**, because swapping it later, once other tables have foreign keys to it, is painful.

`settings.AUTH_USER_MODEL = "accounts.User"` tells Django (and `get_user_model()`) which model is "the user".

### 2.2 `AbstractBaseUser`
We inherit from `AbstractBaseUser`, Django's *minimal* user base class. It gives us:
- a `password` field (stores the **hash**, never the password)
- `last_login`
- `set_password(raw)` hashes and stores; `check_password(raw)` verifies, and upgrades the hash if the algorithm is outdated
- `is_authenticated = True` (a real user, as opposed to `AnonymousUser`)

We deliberately **didn't** use `PermissionsMixin` (groups, per-object permissions, superuser flags). Three roles don't need that machinery.

### 2.3 Field by field

```python
id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
```
**UUID instead of an auto-increment integer.** This ID leaves the service: it becomes the JWT `sub`, `Booking.user_id` and `Event.organizer_id`. Sequential IDs leak information ("user 1,204 just registered, so they have about 1,200 users") and invite **enumeration attacks** (`/users/1`, `/users/2`, …). UUIDv4 is 122 random bits, so it can't be guessed. A second benefit: any service can create IDs without asking a central database.

```python
email = models.EmailField(max_length=254, unique=True)
```
254 is the maximum length of a valid email address (RFC 5321). `unique=True` creates a **unique index**: the database itself refuses duplicates (section 6).

```python
role = models.CharField(max_length=16, choices=Role.choices, default=Role.CUSTOMER, db_index=True)
```
`db_index=True` because admins filter users by role. `choices` restricts the values *in Django*; the CHECK constraint (below) restricts them *in the database*.

```python
is_active = models.BooleanField(default=True)
```
**Soft deactivation instead of deletion.** Other services hold this user's UUID forever (bookings, events). Deleting the row would leave them with references to nobody. `AbstractBaseUser` and Django's `ModelBackend` already honour `is_active`: inactive users can't log in.

```python
tokens_valid_after = models.DateTimeField(null=True, blank=True)
```
The **revocation cut-off**: access tokens issued before this moment are rejected. Explained fully in chapter 03.

```python
date_joined = models.DateTimeField(default=timezone.now)   # note: the function, not timezone.now()
updated_at  = models.DateTimeField(auto_now=True)           # set on every save()
```
`default=timezone.now` passes the *function*, so it is called for each new row. Writing `timezone.now()` would evaluate **once at import**, and every user would get the server's start time.

### 2.4 `TextChoices`
```python
class Role(models.TextChoices):
    CUSTOMER = "customer", "Customer"
```
This is an enum whose members are strings. `Role.CUSTOMER == "customer"` is `True`. Code reads clearly (`role == Role.ADMIN`), the stored value is plain readable text, and `Role.values` gives `["customer", "organizer", "admin"]` for constraints.

### 2.5 Email normalisation
```python
def normalize_email(email): return (email or "").strip().lower()
```
Django's own `normalize_email` lower-cases only the **domain**, because RFC 5321 technically allows case-sensitive local parts. No real mail provider treats `Alice@x.com` and `alice@x.com` as different mailboxes. Treating them as two accounts causes support nightmares and lets attackers register look-alike accounts. So we fold the whole address.

### 2.6 Database constraints: defence in depth
```python
models.CheckConstraint(condition=models.Q(email=Lower("email")), name="users_email_lowercase"),
models.CheckConstraint(condition=models.Q(role__in=Role.values), name="users_role_valid"),
```
A **CHECK constraint** is a rule PostgreSQL evaluates on every INSERT and UPDATE. The application already normalises emails, so why also check in the database? Because the application is **not the only writer**: raw SQL, a future bulk import, or a bug in new code can all bypass Python. The test `test_database_rejects_non_normalised_email_even_if_code_is_bypassed` uses `bulk_create` (which skips our manager) and proves the database still says no.

> **Principle:** the application validates for nice error messages; the database enforces for correctness. You'll use this same principle in Phase 12 to make double-booking impossible.

### 2.7 The manager (`UserManager`)
A **manager** is the `User.objects` interface. Ours:
- `create_user(email, password)` normalises the email, **hashes** the password via `set_password`, and saves. With `password=None`, Django stores an *unusable* password (the account can't log in with a password at all).
- `create_superuser(...)` forces `role=ADMIN`. `python manage.py createsuperuser` calls this, which makes it **the only way to create an admin**. There is no API path to self-promote.
- `get_by_natural_key(email)` is what Django's login backend calls to find a user. Normalising here makes **login case-insensitive** for free.
- `use_in_migrations = True` makes the manager available inside data migrations.

`USERNAME_FIELD = "email"` tells Django the login identifier is the email. `REQUIRED_FIELDS = []` means `createsuperuser` asks only for email and password.

---

## 3. Passwords: hashing, Argon2id and upgrades

### 3.1 Why hash at all?
If the database leaks (a backup, an SQL injection, an insider), plaintext passwords would compromise users on **every other site** where they reused them. A **hash** is a one-way function: you can check a password against it, but not reverse it.

### 3.2 Why a *slow* hash?
Attackers with a leaked hash guess offline: hash "password1", compare; hash "123456", compare; billions per second on GPUs if the hash is fast (SHA-256, MD5). Password hashes are deliberately **slow and memory-hungry**, so each guess costs real resources.

### 3.3 Salt
Each hash includes a random **salt**. Two users with the same password get different hashes, and precomputed "rainbow tables" become useless. Django generates salts automatically.

### 3.4 Argon2id
Argon2 won the 2015 Password Hashing Competition. **Argon2id** is the variant recommended for passwords. It is **memory-hard**: each guess needs about 100 MB of RAM, which GPUs, with lots of cores but little memory per core, handle badly.

A stored hash looks like:
```
argon2$argon2id$v=19$m=102400,t=2,p=8$<salt>$<hash>
        │        │     │       │   │
        variant  ver   memory  time parallelism
```
**The parameters are stored inside the hash.** That's what makes upgrades possible.

### 3.5 `PASSWORD_HASHERS` and transparent upgrades
```python
PASSWORD_HASHERS = ["...Argon2PasswordHasher", "...PBKDF2PasswordHasher"]
```
- The **first** hasher is used for all *new* hashes.
- The others can still **verify** old hashes.
- When a user with an old PBKDF2 hash logs in successfully, `check_password` notices the hash is outdated, **re-hashes with Argon2id and saves it**. The test `test_legacy_pbkdf2_hash_is_upgraded_to_argon2_on_login` proves it. This is how real systems migrate millions of users without forcing password resets.

### 3.6 Password validators
`AUTH_PASSWORD_VALIDATORS` rejects passwords that are:
- shorter than 10 characters
- in a list of ~20,000 common passwords
- entirely numeric
- too similar to the email or name

### 3.7 The 128-character cap (a DoS defence)
```python
password = serializers.CharField(..., max_length=PASSWORD_MAX_LENGTH)   # 128
```
Hashing cost grows with input length. Without a cap, one request with a 1 MB "password" can pin a CPU core. Ten such requests per second take the service down. The serializer rejects the request **before** any hashing.

### 3.8 `trim_whitespace=False`
DRF strips leading and trailing spaces from `CharField` by default. For a password, `" secret "` and `"secret"` must be **different**. Silently trimming would lock out users whose password ends in a space.

---

## 4. Serializers (`serializers.py`)

A DRF **serializer** does two jobs:
1. **Input**: validate untrusted JSON and turn it into clean Python data (`serializer.is_valid()` → `serializer.validated_data`).
2. **Output**: turn model instances into JSON-ready dicts (`UserSerializer(user).data`).

### 4.1 `Serializer` vs `ModelSerializer`
- `ModelSerializer` generates fields from the model (`UserSerializer`, `AdminUserSerializer`).
- Plain `Serializer` declares fields by hand. We use it when the input doesn't map one-to-one onto a model (`RegisterSerializer`, `PasswordChangeSerializer`).

### 4.2 The validation pipeline
```
is_valid()
 ├── each field validates itself      (EmailField format, max_length, ChoiceField membership)
 ├── validate_<field>() methods       (none here)
 └── validate(self, attrs)            cross-field rules → our password-strength check needs email + name
```
Any `ValidationError` → `400` with field-level details, rendered by our error handler as `code: "validation_error"`.

### 4.3 Mass-assignment protection
`RegisterSerializer` has **no `role` field**. DRF **ignores unknown input keys**, so `{"email": ..., "password": ..., "role": "admin"}` creates a **customer**. This vulnerability class ("mass assignment") has hit real companies, including GitHub in 2012. The test `test_client_cannot_self_assign_role` guards it.

Same idea for `UserSerializer.read_only_fields = ["id", "email", "role", "is_active", "date_joined"]`. With `PATCH /users/me`, a user can change only `full_name`.

**Why can't users change their email?** Changing the login identifier requires proving you own the new address (a verification email). We have no notification service, so it's simply not offered. That's better than offering it insecurely.

### 4.4 Converting Django errors to DRF errors
`password_validation.validate_password` raises **Django's** `ValidationError`, which DRF doesn't recognise. Unconverted, it becomes a **500**. We catch it and re-raise DRF's `serializers.ValidationError`. A test (`..._weak_new_password_is_400_not_500`) guards this. This was a real bug caught while building.

---

## 5. The services layer (`services.py`)

Each function is one **use-case** with its rules in one place. The interesting rules:

| Function | Key rules |
|---|---|
| `register_user` | INSERT-and-catch (no pre-check), savepoint, 409 on duplicate |
| `change_password` | verify current password → validate new → save + **revoke all sessions** in one transaction |
| `set_user_active` | row lock, can't modify self, idempotent no-op, revoke on deactivation |
| `change_role` | row lock, can't modify self, idempotent no-op, **revoke on any role change** |

Sections 6–8 explain the concepts these rely on.

---

## 6. Race conditions and "check-then-act"

### 6.1 The bug we avoided
The obvious registration code:
```python
if User.objects.filter(email=email).exists():   # CHECK
    raise EmailAlreadyRegistered()
User.objects.create_user(email=email, ...)       # ACT
```
Two requests arrive at the same moment:

```
time   Request A                         Request B
 t1    exists("bob@x") → False
 t2                                      exists("bob@x") → False
 t3    INSERT bob@x  ✔
 t4                                      INSERT bob@x  ✔   ← duplicate!
```
Both checks ran before either insert. This is a **TOCTOU** race (time-of-check to time-of-use). It isn't theoretical: double-clicked buttons and client retries cause it constantly.

### 6.2 The fix: let the database decide
```python
try:
    with transaction.atomic():
        user = User.objects.create_user(...)
except IntegrityError as exc:
    raise EmailAlreadyRegistered() from exc
```
The **UNIQUE index** is checked *atomically inside* PostgreSQL. Of two concurrent INSERTs, exactly one succeeds. The other waits for the first to commit and then fails with `IntegrityError`. No race is possible.

The test `test_concurrent_registration_of_same_email_creates_exactly_one_user` starts **5 real threads** that register at the same instant (using a `threading.Barrier`), with mixed-case emails, and asserts exactly one "created" and four "taken".

> **This is the most important idea for the whole project.** Phase 12's "no double booking" uses exactly the same principle: the database, not the application, is the final arbiter of uniqueness.

### 6.3 `raise ... from exc`
`from exc` chains the original exception, so logs show both "EmailAlreadyRegistered" and the underlying `IntegrityError`. The detail is kept for debugging, and the client still sees a clean 409.

---

## 7. Transactions and savepoints (`transaction.atomic`)

**A transaction** is a group of SQL statements that succeed or fail **together**. Either all changes become visible (COMMIT) or none do (ROLLBACK).

```python
with transaction.atomic():
    user.set_password(new_password)
    user.save(...)
    revoke_all_sessions(user, reason="password_changed")
```
If `revoke_all_sessions` failed halfway, the password change is rolled back too. You can never end up with "password changed but old sessions still alive".

**Nested `atomic()` = savepoint.** If code is already inside a transaction (e.g. a test, or a caller's `atomic`), an inner `atomic()` creates a **savepoint**: a bookmark you can roll back to without abandoning the outer transaction. That's why `register_user` wraps the INSERT in `atomic()`. After an `IntegrityError`, PostgreSQL marks the whole transaction as failed ("current transaction is aborted…"). Rolling back to the savepoint makes the outer transaction usable again.

**Exceptions inside `atomic()` roll back.** Leaving the block by an exception means rollback; leaving normally means commit (or release of the savepoint). Chapter 03 shows a security bug that comes from forgetting this.

---

## 8. Row locks: `select_for_update()`

```python
with transaction.atomic():
    target = User.objects.select_for_update().get(pk=target_id)
```
This generates `SELECT … FOR UPDATE`. PostgreSQL places a **row lock** on that user until the transaction ends. Another transaction trying to lock the same row **waits**.

**Scenario it prevents:** two admins act at the same moment, one deactivating Alice and one promoting her. Without the lock, both read the old row, both decide, both write, and one write silently overwrites the other's decision (a **lost update**). With the lock, the second admin's transaction waits, then reads the **already-updated** row and decides based on current state.

**Important:** `select_for_update()` only works **inside** a transaction. Outside one, Django raises an error. The lock lasts until commit or rollback.

---

## 9. Business rules worth noticing

**Admins can't change their own role or status** (`CannotModifySelf`, 409). This prevents:
- an admin locking themselves out by accident
- the platform ending up with **zero admins**: the acting admin always remains an admin, so at least one always exists

**Idempotent no-ops.** Setting `is_active=false` on an already-inactive user returns success **without** revoking again or (later) publishing another event. An operation is *idempotent* if doing it twice has the same effect as once. Clients and retries depend on this property. It's a major theme of Phase 16.

**Every role change revokes tokens.** The role is copied *into* every access token (chapter 03). If an organizer is demoted to customer and we didn't revoke, their existing token would still say `"role": "organizer"` for up to 5 minutes. **Promotion** also revokes, so the user logs in again and gets a token with the new role.

---

## 10. Views (`views.py`)

### 10.1 `APIView` vs generic views
- `APIView`: you write `get()`, `post()` and so on yourself. Used where the logic is custom (`RegisterView`, `PasswordChangeView`, the admin detail and role views).
- Generic views (`ListAPIView`, `RetrieveUpdateAPIView`) provide standard behaviour from a queryset and serializer. `MeView` overrides `get_object()` to return `request.user`, so there's no ID in the URL and no way to read someone else's profile.

### 10.2 Authentication vs permission vs throttling
For every request, DRF runs these **in order** before your method:
```
authentication  → "WHO are you?"     sets request.user (or AnonymousUser)
permissions     → "MAY you do this?"  IsAuthenticated, IsAdminRole …
throttling      → "TOO OFTEN?"        rate limits
your view method
```
- Authentication failed or missing, when required → **401 Unauthorized** (really "unauthenticated").
- Authenticated but not allowed → **403 Forbidden**.

### 10.3 Why public endpoints set `authentication_classes = []`
```python
class RegisterView(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]
```
DRF authenticates **lazily**, the first time something reads `request.user`. The **throttle** reads `request.user` (to decide whether to key by user or by IP). So a client that sends an **expired** token to `/auth/register` or `/auth/login` would get **401** from a public endpoint. That's confusing, and it breaks "log in again because your token expired". With no authenticators, the `Authorization` header is ignored there.

### 10.4 `IsAdminRole` (`permissions.py`)
```python
return bool(user and user.is_authenticated and user.role == Role.ADMIN)
```
`is_authenticated` is checked first because `AnonymousUser` has no `role` attribute. In the User Service, `request.user.role` comes **from the database**, not the token (chapter 03), so a promotion or demotion is visible immediately.

### 10.5 Pagination and stable ordering
```python
"DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.LimitOffsetPagination", "PAGE_SIZE": 50
qs = User.objects.order_by("date_joined", "id")
```
`?limit=50&offset=100` pages through results. The response includes `count`, `next` and `previous`. **Stable ordering is mandatory:** without `ORDER BY`, PostgreSQL may return rows in any order, so page 2 could repeat or skip rows from page 1. `id` is a tiebreaker for users who joined in the same microsecond. (In Phase 9 you'll see why offset pagination gets slow for deep pages and learn `search_after`/keyset pagination.)

### 10.6 Path converters
`path("admin/users/<uuid:user_id>", ...)` only matches valid UUIDs. `/admin/users/abc` returns 404 before reaching the view, and the view receives a real `uuid.UUID` object.

---

## 11. Rate limiting (`throttling.py`)

### 11.1 Why
- **Login**: stop password guessing.
- **Register**: stop mass account creation.
- **Refresh**: limit abuse of stolen refresh tokens.

### 11.2 How DRF throttling works
`ScopedRateThrottle` with `throttle_scope = "login"` and rate `"10/min"`:
1. Build a cache key: `throttle_login_<client IP>` (or `<user id>` when authenticated).
2. Load from the cache (Redis) the **list of timestamps** of this client's recent requests.
3. Drop timestamps older than 60 s.
4. If 10 remain → **reject with 429** and a `Retry-After` header. Else append "now" and allow.

This is a **sliding window log**. It's simple and exact, but stores one timestamp per request. It is fine for these rates (Phase 18 uses Redis directly for higher volumes).

### 11.3 Fail-open
The counters live in Redis. If Redis is down, DRF's throttle raises, and **every login returns 500**: a cache outage becomes an authentication outage. Our subclass catches the error, logs a warning and **allows** the request.

| | Fail-open (our choice) | Fail-closed |
|---|---|---|
| Redis down | Logins work, brute-force protection off | Nobody can log in |
| Right for | Availability-sensitive consumer apps | Banks, admin panels |

We accept the risk because Argon2's cost still limits guessing speed, and Redis outages are short and alerted on. The test `test_throttle_fails_open_when_cache_is_down` proves it (never a 500, never a 429).

### 11.4 Known limitations (honest list)
- The limit is per IP, so many users behind one office NAT share a budget.
- A **distributed** attack (many IPs → one account) isn't stopped. A per-account counter would help.
- `REMOTE_ADDR` behind a proxy is the proxy's IP. Trusting `X-Forwarded-For` requires knowing your proxy chain, otherwise clients can spoof it.

---

## 12. Admin user management endpoints

| Endpoint | What happens inside |
|---|---|
| `GET /admin/users?role=organizer&is_active=true&email=ali` | filtered, ordered, paginated queryset |
| `PATCH /admin/users/{id}` `{"is_active": false}` | `set_user_active`: lock row → self-check → update → revoke sessions |
| `PATCH /admin/users/{id}/role` `{"role": "organizer"}` | `change_role`: lock row → self-check → update → revoke sessions |

The views first call `get_object_or_404`, so an unknown UUID returns a proper **404** (not a 500 from `.get()` inside the service).

---

## Self-check

1. Why must the custom user model exist from the first migration?
2. Give two reasons the user ID is a UUID and not an integer.
3. The app already lower-cases emails. Why also a CHECK constraint?
4. Explain how a user's PBKDF2 hash becomes an Argon2 hash without them doing anything.
5. Why is password length capped at 128 characters?
6. What does "memory-hard" mean, and why does it hurt GPU attackers?
7. Draw the timeline of the check-then-act registration race. How does the UNIQUE constraint fix it?
8. What happens to the outer transaction after an `IntegrityError` if there's no savepoint?
9. What does `select_for_update()` prevent in `change_role`? Name the anomaly.
10. Why does `/auth/register` set `authentication_classes = []`?
11. 401 vs 403: give an example of each from our API.
12. Why must a paginated query have a deterministic `ORDER BY`?
13. Fail-open vs fail-closed: what did we choose for throttling, and what is the risk?
14. Why can't an admin demote themselves?
