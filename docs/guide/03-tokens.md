# 03 · Tokens and Login

📁 Folder: `services/user_service/tokens/`

---

## The big idea

After you log in, how does the server remember who you are?

**Our way:** after login, you get a **signed note**, a token, saying:
> "This is user 105e06a1, role customer, valid until 17:27." — signed, User Service

You show this note with every request. Any service can **check the signature** and trust it, without asking anyone.

Think of a **concert wristband**: the guard just looks at it. He doesn't phone the ticket office for every person.

---

## Two tokens

| | Access token | Refresh token |
|---|---|---|
| Lives for | **5 minutes** | **14 days** |
| Used for | Every request | Only to get a new access token |
| Can be cancelled instantly? | No | Yes |

**Why two?** An access token can't be cancelled (nobody keeps a list of them), so we make it short-lived: if stolen, it's useless after 5 minutes. The refresh token is stored in our database, so we *can* cancel it. It's what keeps you logged in for 14 days.

---

## What's inside the access token (JWT)

A JWT has 3 parts separated by dots: `header.payload.signature`

```json
header:  {"alg": "RS256", "kid": "20261217-ddccfa6d"}
payload: {"sub": "105e06a1-...", "role": "customer", "iat": 1797528117, "exp": 1797528417,
          "iss": "ticketing-user-service", "aud": "ticketing-api", "jti": "..."}
```

| Field | Meaning |
|---|---|
| `sub` | Who you are (user ID) |
| `role` | What you can do |
| `iat` / `exp` | When it was made / when it expires |
| `iss` | Who made it (us) |
| `aud` | Who it's for (our API) |
| `kid` | Which key signed it |

⚠️ **Anyone can read a JWT.** It's only encoded, not encrypted. So we never put secrets or emails in it.

✍️ **The signature** makes it tamper-proof. Change `"customer"` to `"admin"` and the signature no longer matches, so it's rejected. (Test: `test_tampered_payload_is_rejected`.)

---

## Private key and public key (RS256)

- The **private key** *signs* tokens. Only the User Service has it.
- The **public key** *checks* tokens. Everyone can have it.

It's like a wax seal: only the king has the seal stamp (private key), but everyone knows what the seal looks like (public key).

**Why this matters:** even if a hacker breaks into the Booking Service, they only find the public key. **They can't make fake tokens.**

The public keys are published at:
```
http://localhost:8001/.well-known/jwks.json
```

---

## Attacks we block

**1. `alg: none`.** An attacker sends a token whose header says "no signature needed". A careless server accepts it. **We only accept `RS256`**, so it's rejected.

**2. Algorithm switch trick.** The attacker uses our *public* key as a password to make a different kind of signature (HS256). A careless server that follows the token's `alg` field gets fooled. **We always decide the algorithm ourselves**, never the token.

> 🔑 Rule: the server decides how to check the token, not the token itself.

Both attacks have tests in `tests/test_jwt.py`.

---

## Login, step by step

📄 File: `tokens/views.py` → `LoginView`

1. Find the user by email (lowercased).
2. Check the password with Argon2.
3. Create a refresh token and save its hash.
4. Create an access token and sign it.
5. Return both.

🔒 **Same error for everything:** wrong password, unknown email and blocked account all return the same `invalid_credentials`. Otherwise attackers could discover which emails are registered.

🔒 **Same speed for everything:** even for an unknown email, Django still runs the slow password check. Otherwise "unknown email" would answer faster and give the secret away.

---

## Refresh tokens: use once, then swap

📄 File: `tokens/refresh.py`

Every time you use a refresh token, you get a **new** one and the old one is used up:
```
login → R1 → (refresh) → R2 → (refresh) → R3
```

### Catching a thief
If someone steals R1 and both you and the thief use it, one of you presents an **already-used** token. We can't tell who the thief is, so we **cancel the whole chain** (R1, R2, R3 and everything after). You log in again; the thief is locked out.

### The two-tabs problem
You have 2 browser tabs. Both refresh at the **same moment** with R1. Without care, the second tab looks like a thief, and you get logged out for no reason.

**Our fix, in 3 parts:**
1. **Lock the row**, so only one tab refreshes at a time and the other waits.
2. **Remember the answer for 10 seconds** (in Redis).
3. When the second tab arrives within 10 s, **give it the same new tokens**. No alarm.

We tested this with 2 real threads at the same moment: both get the same tokens, and nobody is logged out.

### A sneaky bug we avoided
When we detect a thief, we cancel the chain **and then** raise the error. If we raised the error *inside* the database transaction, the cancellation would be **undone**: the error rolls everything back. The thief would get a "401" but their token would still work!

We proved our test catches this: we put the bug in on purpose, the test failed, and we removed it.

---

## Logging out

- **Logout:** cancels your refresh token chain. Your current access token still works for up to 5 minutes; that's the trade-off of short tokens.
- **Logout everywhere:** cancels all chains, and also sets a time stamp (next section).

---

## Cancelling all tokens at once

📄 File: `tokens/revocation.py`

We can't list every access token, because we don't store them. So we store **one time**:
> `tokens_valid_after = 12:00:00` → "Reject any token made before 12:00:00."

This happens on password change, block, role change and logout-everywhere.

**Why whole seconds?** A token's `iat` time is in whole seconds. If we stored 12:00:00.400, a *new* login at 12:00:00.900 would get `iat = 12:00:00`, which looks "older", and the fresh token would be rejected. Rounding down fixes it. The tiny cost: a token made in that same second, just before, also survives. That's at most 1 second.

---

## Signing keys

📄 Files: `tokens/models.py` (SigningKey), `tokens/keys.py`

**Stored encrypted.** The private key is encrypted in the database. A stolen database backup alone can't make tokens; you'd also need the encryption key from the environment.

**Changing keys safely (rotation):**
```
1. Create the new key → publish it, but don't use it yet
2. Wait 5 minutes     → every service has downloaded it
3. Start using it     → the old key retires
4. Wait 5 minutes     → old tokens have expired
5. Delete the old key
```
If we used a new key immediately, other services wouldn't know it yet and would reject every new login. The code **refuses to skip the waits** (unless forced in an emergency).

**Only one active key, guaranteed by the database.** If two containers start at the same time and both try to create the first key, the database lets only one win. The other just uses it.

---

## Quick quiz

1. Why is the access token only 5 minutes?
2. Can a hacked Booking Service create fake tokens? Why not?
3. What does "the server decides the algorithm" protect against?
4. What happens when a used refresh token is presented again?
5. How do we stop two tabs from logging the user out?
6. Why must we raise the error *after* the transaction?
