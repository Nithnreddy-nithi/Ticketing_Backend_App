# 07 · Other Services Checking Tokens (Phase 5)

📁 Folder: `libs/ticketing_auth/` (shared code installed into Event, Search and Booking)

---

## The problem

Booking gets a request with a token. How does it know the token is real?

❌ **Bad idea:** ask the User Service every time.
- Every request gets slower.
- During a big sale, the User Service gets crushed.
- If the User Service is down, **nobody can do anything**.

✅ **Our idea:** Booking downloads the User Service's **public key once** and checks signatures itself, like the concert guard who knows what a real wristband looks like.

### We proved it works
- **41 requests** to Event and Booking → only **2** key downloads from the User Service.
- **Switched the User Service off** → Event and Booking still worked.
- **Restarted Event** while the User Service was off → still worked.

---

## The files

| File | Job |
|---|---|
| `jwks.py` | Downloads and remembers the public keys |
| `verifier.py` | Checks a token |
| `revocation.py` | Checks "was this user logged out everywhere?" |
| `principal.py` | `TokenUser`: who is calling (id + role) |
| `authentication.py` | Plugs it all into Django REST Framework |
| `permissions.py` | "Only organizers", "only the owner", … |
| `views.py` | `/api/v1/auth/whoami`, to see it work |
| `testing.py` | Fake keys for tests |

---

## Remembering the keys (`jwks.py`)

Keys are looked up in **3 places**, fastest first:

```
1. Memory    → instant
2. Redis     → shared by all copies of the service; survives restarts
3. Download  → from the User Service, only if 1 and 2 don't have it
```

**Why Redis too?** Each service runs several copies (workers). The first copy downloads the key and puts it in Redis, and the others take it from there. A restarted container also finds it there, even if the User Service is down.

### Five smart rules

**1. Keys are fresh for 5 minutes.** After that, download again.

**2. New key? Download once.** When the User Service starts using a new key, tokens arrive with an unknown `kid`. We download the key list again and find it.

**3. …but at most once a minute.** An attacker could send tokens with random fake `kid`s. Without a limit, every fake token would make us download again, and we'd be attacking our own User Service. So: max one extra download per minute.

**4. User Service down? Keep using the old keys** for up to 6 hours. Public keys don't stop being valid on their own. After 6 hours, we give up and answer 503.

**5. Don't keep retrying.** If a download fails, wait a minute before trying again. Otherwise every request would wait 2 seconds for a timeout while the User Service is down.

### Many requests at once
A new container gets 20 requests at the same instant, and its memory is empty. Without care: **20 downloads**. With 50 containers, 1,000 downloads at once.

**Fix:** a lock. One request downloads, and the other 19 **wait** and reuse the result. Tested: 20 threads → exactly 1 download.

---

## Checking a token (`verifier.py`)

In order, cheapest first:
1. Can we read the header? Is there a `kid`?
2. Is the algorithm `RS256`? (Checked **before** looking up keys, so junk tokens cost nothing.)
3. Find the public key for this `kid`.
4. Signature OK? Made by us? For us? Not expired?
5. Is `sub` a real UUID? Is `role` one we know?

Same rules and same error codes as the User Service.

---

## 401 or 503?

| Situation | Answer | What the app should do |
|---|---|---|
| Bad, expired or fake token | **401** | Refresh or log in again |
| *We* can't get the keys | **503** | Keep the token, try again later |

If we answered 401 when it's *our* problem, apps would throw away good tokens and everyone would have to log in again.

---

## "Logged out everywhere" (`revocation.py`)

Redis can hold a note per user:
```
auth:revoked_before:<user id> = 12:00:00
```
A token made before that time → `401 token_revoked`.

- **If Redis is down:** we let the token through. The risk is small: tokens expire in 5 minutes anyway.
- **But if keys are missing:** we block. We can never accept a token we can't check.

⚠️ **Gap for now:** nobody writes these notes yet. In Phase 7, the User Service will send a message ("user X logged out everywhere") and the services will write the note. Until then, after a password change, Event and Booking accept the old token for up to 5 minutes.

---

## Who is calling (`principal.py`)

`request.user` is a small `TokenUser` with just an **id** and a **role**, straight from the token. No email, no name: Event and Booking don't own user data.

---

## Permissions (`permissions.py`)

Two different questions:

| Question | Example | Class |
|---|---|---|
| Is this *kind* of user allowed? | Only organizers can create events | `IsOrganizerOrAdmin` |
| Is *this* user allowed on *this* thing? | Only the event's owner can edit it | `IsOwnerOrAdmin` |

You need both. Checking only the role would let any organizer edit *anyone's* event by changing the ID in the URL. That bug has a name: **IDOR**.

---

## Login required by default

Every endpoint now needs a token **unless it says otherwise**. If someone forgets to add a permission, the endpoint stays closed instead of open. Health checks stay public.

---

## Tests without the User Service (`testing.py`)

```python
install_test_keys()                       # create a fake key pair
token = make_token(role="organizer")      # make a real signed token with it
```

Tests are fast and never touch the network.

The library's own tests use a **real mini web server** pretending to be the User Service (it can go down, return errors and so on), plus a **fake clock** to jump 6 hours ahead instantly.

---

## Bugs the tests caught while building this

1. **New containers failed their first burst of traffic.** When many requests came at once, all but one gave up instead of waiting for the download. Fixed: they now wait.
2. **One timer did two jobs**, so normal key refreshes were wrongly delayed. Fixed: two separate timers.
3. **Helper functions named `test_...`** were run by pytest as if they were tests. Renamed.

---

## Quick quiz

1. Where are keys looked up, in what order, and why Redis?
2. Why limit extra downloads to once per minute?
3. What happens when the User Service is down for 1 hour? For 7 hours?
4. When do we answer 503 instead of 401?
5. What's IDOR, and which permission stops it?
6. What's the current gap with "logout everywhere"?
