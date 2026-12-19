# 02 · Users and Passwords

📁 Folder: `services/user_service/accounts/`

---

## How the code is organised

Think of a restaurant:

| Restaurant | Our code | Job |
|---|---|---|
| Waiter | `views.py` | Takes the order (the HTTP request), brings the result |
| Chef | `services.py` | Follows the recipes (the business rules) |
| Fridge | `models.py` | Stores things, with strict rules about what goes in |

The waiter never cooks. That way the same recipe works whether the order comes from the API, a command or a test.

---

## The User model

📄 File: `accounts/models.py`

| Field | Simple explanation |
|---|---|
| `id` | A random UUID like `105e06a1-...`, not 1, 2, 3 |
| `email` | Unique and always lowercase |
| `password` | The **hash**, never the real password |
| `role` | `customer`, `organizer` or `admin` |
| `is_active` | `False` = blocked. We never delete users. |
| `tokens_valid_after` | "Reject any token made before this time" (chapter 03) |

**Why random IDs?** With 1, 2, 3, anyone can guess other users' IDs and count how many users you have. Random IDs can't be guessed.

**Why never delete users?** Other services keep the user's ID, for example in old bookings. Deleting would leave them pointing at nobody, so we just block the account.

**Why lowercase email?** So `Alice@Gmail.com` and `alice@gmail.com` can't become two accounts.

The **database also checks** that emails are lowercase. Even if some code forgets, the database refuses. Two locks are better than one.

**Admins** can only be created with `python manage.py createsuperuser`. There is no way to become admin through the API.

---

## Passwords: never store the real one

📄 Settings: `PASSWORD_HASHERS` in `config/settings.py`

We store a **hash**: a scrambled version that can't be turned back into the password. At login, we hash what the user typed and compare.

We use **Argon2id**, a hash that is deliberately **slow and needs lots of memory**:
- For one login that's nothing (~0.1 s).
- For an attacker guessing billions of passwords, it's extremely expensive.

Each hash also includes a random **salt**, so two users with the same password get different hashes.

**Automatic upgrade:** if an old user has an older-style hash, it's quietly upgraded to Argon2 the next time they log in. They don't notice anything.

**Other password rules:**
- At least 10 characters, not common (like `password123`), not all numbers.
- **At most 128 characters.** A huge password (say 1 MB) would take the slow hash forever, which is an easy way to crash the server.
- Spaces are **not** trimmed. `" secret "` and `"secret"` are different passwords.

---

## Checking what the client sends

📄 File: `accounts/serializers.py`

A **serializer** checks incoming data (is it a valid email? long enough?) and formats outgoing data.

🔒 **Important trick:** the registration form has **no `role` field**. If someone sends `{"role": "admin"}`, it's simply ignored and they become a normal customer. We have a test for this.

---

## The race condition (very important!)

📄 File: `accounts/services.py` → `register_user`

The "obvious" code:
```python
if email already exists:  error
else:                     create user
```

The problem: two requests arrive **at the exact same moment**.
```
Request A: does bob@x exist? → No
Request B: does bob@x exist? → No
Request A: create bob@x ✔
Request B: create bob@x ✔   ← duplicate!
```

**Our fix:** don't check first. Just try to insert. The database has a **UNIQUE rule** on email, so only one insert can win, and the other gets an error, which we turn into `409 email_taken`.

We tested this with **5 threads at once**: exactly 1 account was created.

> 💡 Remember this idea: **let the database decide.** We'll use the exact same trick later to stop two people booking the same seat.

---

## Transactions: all or nothing

```python
with transaction.atomic():
    change the password
    log the user out everywhere
```

Either **both** happen or **neither** does. You can never end up with "password changed, but old logins still work".

---

## Row locks: one at a time

📄 File: `accounts/services.py` → `change_role`, `set_user_active`

```python
User.objects.select_for_update().get(pk=...)
```

This **locks** that user's row. If two admins edit the same user at the same moment, the second one waits for the first to finish. Without it, one admin's change could silently overwrite the other's.

---

## Small rules worth knowing

- **Admins can't change their own role or block themselves.** That way there is always at least one admin left.
- **Changing someone's role logs them out.** Their old token still says the old role, so they must log in again.
- **Doing the same thing twice is harmless.** Blocking an already-blocked user just does nothing.

---

## 401 vs 403

| Code | Meaning | Example |
|---|---|---|
| **401** | "I don't know who you are" | No token, or a bad token |
| **403** | "I know you, but you're not allowed" | A customer calling an admin endpoint |

---

## Rate limiting

📄 File: `accounts/throttling.py`

Login is limited to **10 tries per minute per IP** to stop password guessing. Too many → `429 Too Many Requests`.

The counters live in Redis. **If Redis is down, we let requests through** rather than block every login. Brute-force protection is off for a while, but users can still log in. That's a conscious choice.

---

## Quick quiz

1. Why random UUIDs instead of 1, 2, 3?
2. Why is Argon2 *deliberately* slow?
3. What happens if someone sends `"role": "admin"` when signing up?
4. Explain the double-registration race in your own words. How does UNIQUE fix it?
5. What's the difference between 401 and 403?
