# Chapter 04 — Testing Concepts

77 tests: 61 in the User Service, 16 across the skeletons. This chapter explains the **techniques** they use, so you can write your own in later phases.

Run them:
```powershell
docker compose exec user-service pytest -q                        # all
docker compose exec user-service pytest -q tests/test_refresh.py  # one file
docker compose exec user-service pytest -q -k two_tabs            # by name
docker compose exec user-service pytest -q -x                     # stop at first failure
```

---

## 1. pytest + pytest-django

- **pytest** finds files named `test_*.py` and functions named `test_*`, and runs them. A plain `assert` is enough: on failure pytest shows both sides of the comparison.
- **pytest-django** sets up Django (from `DJANGO_SETTINGS_MODULE = config.settings_test` in `pytest.ini`), creates a **test database** and gives you fixtures like `client`, `settings` and `db`.

### Test database lifecycle
1. At session start, pytest-django creates `test_users_db` (that's why the role needs `CREATEDB`) and runs all migrations.
2. Each test runs, isolated (see section 3).
3. At the end, the test database is dropped.

Your real `users_db` is never touched.

---

## 2. Fixtures (`tests/conftest.py`)

A **fixture** is a function that prepares something a test needs. A test requests it by naming it as a parameter:
```python
@pytest.fixture
def customer(make_user):
    return make_user("customer@example.com")

def test_me(customer, client_for):      # pytest builds customer, then calls the test
    ...
```
- **Fixtures can use other fixtures** (`customer` uses `make_user`, which uses `db`).
- **Factory fixtures** (`make_user`, `client_for`) return a *function*, so a test can create several objects with different arguments.
- **`autouse=True`** (`_clear_cache`) runs for every test automatically. Here it clears the cache so throttle counters and replay entries can't leak from one test into another.
- **`yield` fixtures**: code before `yield` is setup, code after is teardown.
- **`conftest.py`** is discovered automatically; its fixtures are available to every test in the folder.

### `client_for` and simulated time
```python
def _client(user, issued_seconds_ago=5):
    with patch("tokens.access.time.time", return_value=time.time() - issued_seconds_ago):
        pair = issue_token_pair(user)
```
It returns an `APIClient` already carrying `Authorization: Bearer <real RS256 token>`. The token is issued **as if 5 seconds ago**, like a real session. Without that, a test that issues and revokes in the same second hits the documented 1-second window (chapter 03 §9.1). `patch` (from `unittest.mock`) temporarily replaces `time.time` **inside `tokens.access` only**.

---

## 3. Two kinds of database tests

| Marker | How isolation works | Use when |
|---|---|---|
| `@pytest.mark.django_db` | The test runs **inside a transaction that is rolled back** at the end | Almost always. It's fast. |
| `@pytest.mark.django_db(transaction=True)` | Changes are **really committed**; tables are **truncated** afterwards | Several **threads or connections** must see each other's data |

**Why the concurrency tests need `transaction=True`:** each thread opens its **own** database connection. With the normal marker, the user created by the fixture sits inside an *uncommitted* transaction on the main connection. Other connections can't see uncommitted data (**isolation**), so the threads would find no user. With `transaction=True`, data is committed and visible to every connection, just as in production. It's slower, so use it only where needed.

---

## 4. Testing real concurrency with threads

```python
barrier = threading.Barrier(2)

def tab():
    try:
        barrier.wait()                       # both threads block here…
        results.append(rotate_refresh_token(raw).refresh_token)   # …then fire together
    except RefreshError as exc:
        results.append(exc.error_code)
    finally:
        connection.close()                   # each thread closes ITS db connection

threads = [threading.Thread(target=tab) for _ in range(2)]
for t in threads: t.start()
for t in threads: t.join()
assert results[0] == results[1]
```
- **`threading.Barrier(n)`** makes all `n` threads wait until all have arrived, then releases them simultaneously. Without it, thread 1 might finish before thread 2 even starts, and the test would never actually race.
- **Django connections are per-thread.** Each thread gets its own, and `connection.close()` in `finally` prevents leaked connections, which would stop pytest from dropping the test DB.
- **Assertions run in the main thread** after `join()`. Exceptions inside threads don't fail the test by themselves, so we record outcomes in a list.
- **Flakiness check.** Race tests can pass by luck. We ran them **10 times in a row** and all 10 passed. Do the same whenever you write one.

The two race tests in this project:
- `test_concurrent_registration_of_same_email_creates_exactly_one_user`: 5 threads, the UNIQUE constraint arbitrates.
- `test_two_tabs_refreshing_simultaneously_get_identical_tokens_and_no_revocation`: row lock plus replay cache.

---

## 5. `monkeypatch` and fault injection

`monkeypatch` (a built-in pytest fixture) **temporarily replaces** an attribute and restores it after the test:

```python
class BrokenCache:
    def get(self, *a, **k): raise ConnectionError("redis down")
    set = get

monkeypatch.setattr(FailOpenScopedRateThrottle, "cache", BrokenCache())
```
This simulates **Redis being down** without stopping any real server. Fault injection like this is how you test failure handling deterministically. Used in:
- `test_throttle_fails_open_when_cache_is_down`
- `test_rotation_still_works_when_redis_is_down`
- health tests (pointing `RABBITMQ_URL` at port 1, where nothing listens)

The **`settings` fixture** (pytest-django) works the same way for Django settings: `settings.ACCESS_TOKEN_TTL_SECONDS = -35` produces an already-expired token for `test_expired_token_reports_token_expired`.

---

## 6. `parametrize`: one test, many inputs

```python
@pytest.mark.parametrize("password, fragment", [
    ("short1!", "too short"),
    ("1234567890123", "entirely numeric"),
    ("password1234", "too common"),
])
def test_weak_passwords_rejected(api, password, fragment): ...
```
pytest runs the function once per row and reports each separately. This keeps similar cases together without copy-paste.

---

## 7. Testing attacks by building forged tokens by hand

The JWT security tests don't use PyJWT to create the bad tokens, because PyJWT *refuses* to create some of them (e.g. HS256 with an RSA public key). Instead they assemble the bytes manually:
```python
signing_input = f"{_b64(header)}.{_b64(claims)}"
sig = hmac.new(public_key_pem, signing_input.encode(), hashlib.sha256).digest()
forged = f"{signing_input}.{_b64(sig)}"
```
This is exactly what an attacker would do. If verification ever becomes lax, these tests turn red.

---

## 8. Mutation testing: testing the tests

A test that never fails is worthless. **Mutation testing** asks: *"If I introduce a bug, does a test catch it?"*

We did it by hand for the most dangerous bug in Phase 4:
1. Inserted `raise RefreshError(...)` **inside** the `atomic()` block (the rollback trap).
2. Ran `test_reuse_after_grace…` → **failed** (`assert not True`: the family wasn't revoked).
3. Restored the code → passes.

Now we *know* that test guards that bug. Tools like `mutmut` automate this; doing it by hand for critical code is a great habit.

---

## 9. Testing the boundary of a design decision

`test_documented_one_second_window_token_issued_in_same_second_survives` doesn't test a feature. It **pins a known limitation**: a token issued in the same second as a revocation survives. If someone changes the cut-off semantics, this test fails and forces them to update the docs and the other services. Tests can document design decisions, not just features.

---

## 10. What each test file covers

| File | Focus |
|---|---|
| `test_health.py` (×4 services) | liveness never runs checks; ready = 200/degraded/503; request-ID propagation and log-injection defence |
| `test_registration.py` | Argon2 hash, email normalisation, mass-assignment, 409 duplicates, weak and oversized passwords, DB constraint, **5-thread race** |
| `test_accounts.py` | `/users/me`, password change revokes everything, admin listing and filters, role change revokes, self-modification blocked, deactivation, 404 format, 1-second window |
| `test_jwt.py` | claims, indistinguishable login failures, hash upgrade, **JWKS-only verification**, tampering, `alg:none`, **HS256 confusion**, expiry, audience, unknown kid, malformed headers |
| `test_refresh.py` | rotation, grace replay, **reuse revokes and persists**, other families survive, **2-thread race**, expiry, Redis down, logout, logout-all |
| `test_signing_keys.py` | bootstrap idempotent, one ACTIVE (DB), encrypted at rest, activation guard, **full rotation**, admin API, commands |
| `test_throttling.py` | 429 after limit with `Retry-After`; fail-open on cache failure |

---

## Self-check
1. Why do the race tests use `transaction=True`?
2. What would happen to the race test without `threading.Barrier`?
3. Why must every thread call `connection.close()`?
4. How do we simulate "Redis is down" without stopping Redis?
5. What is mutation testing, and which bug did we verify with it?
6. Why does `client_for` issue tokens "5 seconds ago"?
