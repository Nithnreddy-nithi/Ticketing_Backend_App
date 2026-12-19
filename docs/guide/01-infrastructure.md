# 01 · Docker and Setup

This chapter is about the "plumbing": how everything starts and connects.

---

## Docker in one minute

- An **image** is like a recipe plus all the ingredients: Python, our code, the libraries.
- A **container** is a running copy of that image.

So we can say "start the User Service" and it runs the same way on your laptop, in CI, everywhere.

📄 File: `services/user_service/Dockerfile`

Some lines worth knowing:

```dockerfile
FROM python:3.12-slim              # start from a small Linux with Python
COPY .../requirements.txt ./       # copy the list of libraries FIRST
RUN pip install ...                # install them
COPY services/user_service/ .      # THEN copy our code
USER app                           # don't run as the "root" super-user
```

**Why copy requirements before the code?** Docker remembers each step. If you only change your code, Docker skips the slow "install libraries" step. Builds take seconds instead of minutes.

**Why not root?** If someone hacks the app, they get a weak user, not full control.

---

## Docker Compose: starting everything together

📄 File: `docker-compose.yml`

One command starts all of it:

```powershell
docker compose up -d --build
```

| Container | What it does |
|---|---|
| postgres | The main database |
| redis | Fast memory store (counters, caches) |
| rabbitmq | Message queue, used from Phase 7 |
| elasticsearch | Search engine, used from Phase 8 |
| 4 services | Our apps, on ports 8001–8004 |

**Things to know:**

- **Names are addresses.** Inside Docker, services find each other by name. That's why the settings say `DB_HOST=postgres`, not an IP address.
- **`"8001:8000"`** means "your laptop's port 8001 goes to the container's port 8000".
- **Wait until healthy.** Compose waits for Postgres to be *ready* before starting our apps. Otherwise the app would crash trying to connect too early.
- **Volumes keep data.** Your database survives `docker compose down`. Only `down -v` deletes it.

---

## One database per service, locked down

📄 File: `infra/postgres/init/01-create-databases.sql`

Each service gets its own database **and its own login**:

```sql
CREATE ROLE booking_svc LOGIN PASSWORD '...';
CREATE DATABASE booking_db OWNER booking_svc;
REVOKE CONNECT ON DATABASE booking_db FROM PUBLIC;   -- nobody else may enter
```

So if the Booking Service tries to read the users database, Postgres says **"permission denied"**. We tested this.

**Why so strict?** If services read each other's tables, changing one table breaks other services. Then they can't be changed or deployed separately.

> ⚠️ This SQL runs **only the first time** (when the database is empty). If you change it later, run `docker compose down -v` to start fresh. This deletes your data.

---

## Settings come from environment variables

📄 File: `libs/ticketing_common/src/ticketing_common/env.py`

Passwords, hosts and similar values are **not written in the code**. They come from environment variables. Same code, different settings for laptop, CI and production.

Safety catch: if you run in production mode with the default dev password, the app **refuses to start**. Better a crash than a leak.

---

## Request IDs: tracking one request through the logs

📄 File: `libs/ticketing_common/src/ticketing_common/request_id.py`

Every request gets an ID like `df29d19b...`. It's added to every log line and sent back in the `X-Request-ID` header.

Why? When something breaks, you search that one ID and see the whole story, even across services.

We also **check the incoming ID**. A bad ID containing a newline could write fake lines into our logs, so bad IDs are replaced.

---

## One error format everywhere

📄 File: `libs/ticketing_common/src/ticketing_common/errors.py`

Every error, from every service, looks the same:

```json
{"error": {"code": "email_taken", "message": "An account with this email already exists."},
 "request_id": "df29..."}
```

Programs check the **`code`**. Humans read the **`message`**. The message may change; the code never does.

---

## Health checks: two different questions

📄 File: `libs/ticketing_common/src/ticketing_common/health.py`

| URL | Question | Checks the database? |
|---|---|---|
| `/health/live` | "Is the app running at all?" | **No** |
| `/health/ready` | "Can it handle requests right now?" | Yes |

**Why must "live" not check the database?** If the database has a 30-second hiccup, Docker would think every app is dead and restart them all at once. Restarting doesn't fix a database; it just makes things worse.

"Ready" also knows which parts are **must-have** and which are **nice-to-have**:
- Database down → `503` ("send traffic elsewhere").
- Redis down → `200 degraded` ("still working, with fewer features").

---

## CI: tests run automatically on GitHub

📄 File: `.github/workflows/ci.yml`

Every time you push, GitHub:
1. starts a real PostgreSQL,
2. runs every service's tests (in parallel),
3. checks you didn't forget a database migration,
4. checks the compose file is valid.

Red ❌ = something broke. Green ✅ = safe to continue.

---

## Quick quiz

1. Why do we copy `requirements.txt` before the code?
2. How does one container find another?
3. What happens if Booking tries to read `users_db`?
4. Why doesn't `/health/live` check the database?
5. In an error, which part should programs rely on: `code` or `message`?
