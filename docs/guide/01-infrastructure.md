# Chapter 01 — Infrastructure (Phase 2)

Everything here exists so that four services can run, talk to their dependencies and be tested **identically on every machine**, before any business logic is written.

---

## 1. Monorepo with independently deployable services

**What it is.** One Git repository holds all four services (`services/user_service`, `services/event_service`, …) plus shared libraries (`libs/`). Each service still has its **own** Dockerfile, its own `requirements.txt`, its own database and its own tests.

**Why.**
- One clone gives you the whole system.
- One pull request can change a service *and* the docs describing it.
- CI can test everything together.
- Deployments stay separate: rebuilding `booking-service` never rebuilds `user-service`.

**The alternative is polyrepo** (one repo per service). It gives stronger isolation, but you need versioned packages for shared code, and cross-service changes span several PRs. That is too much overhead for learning.

**What "independently deployable" really requires** (and how we meet it):

| Requirement | How we meet it |
|---|---|
| Own runtime | Own Docker image per service |
| Own data | Own database + own DB login (section 5) |
| No shared tables | Services talk only via REST/events |
| Shared code is a *library*, not a *service* | `libs/ticketing_common` is installed into each image at build time |

---

## 2. Docker: images, containers, Dockerfile

**Image** = a read-only filesystem snapshot plus a start command, e.g. "Debian + Python 3.12 + our code + `gunicorn ...`".
**Container** = a running process started from an image, with its own filesystem layer, network and hostname.

Read `services/user_service/Dockerfile` line by line:

```dockerfile
FROM python:3.12-slim
```
The base image: a small Debian with Python 3.12. `slim` drops compilers and docs (~50 MB instead of ~1 GB). That works because every dependency we use (psycopg, argon2, cryptography) ships pre-built wheels.

```dockerfile
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
```
- `PYTHONDONTWRITEBYTECODE`: don't write `.pyc` files. They are useless in an immutable image.
- `PYTHONUNBUFFERED`: print logs **immediately**. Without it, Python buffers stdout, and `docker compose logs` shows nothing until the buffer fills, or loses the lines if the container crashes.
- `PIP_NO_CACHE_DIR`: don't keep pip's download cache inside the image, which makes it smaller.

```dockerfile
ARG INSTALL_DEV=false
```
A **build-time** variable. Compose passes `INSTALL_DEV=true`, so dev images contain pytest and production images don't. `ARG` exists only while building; `ENV` exists at runtime.

```dockerfile
COPY libs/ticketing_common /opt/libs/ticketing_common
COPY services/user_service/requirements.txt services/user_service/requirements-dev.txt ./
RUN pip install /opt/libs/ticketing_common -r requirements.txt && ...
COPY services/user_service/ .
```
**Layer caching.** Each instruction creates a layer. Docker reuses a layer if its inputs haven't changed. We copy the **requirements first** and install them, and only **then** copy the source code. When you edit a `.py` file, only the last `COPY` reruns, which takes seconds. If we copied the code first, every edit would reinstall every package, which takes minutes.

**Build context.** Compose builds with `context: .` (the repo root) and `dockerfile: services/user_service/Dockerfile`. Docker can only `COPY` files **inside** the context. Using the repo root lets each service copy `libs/`. The cost is that a larger context gets sent to the Docker daemon; a `.dockerignore` can trim it later.

```dockerfile
RUN useradd --create-home --uid 1000 app && chown -R app /app
USER app
```
**Don't run as root.** If an attacker exploits the app, they get an unprivileged user, not root inside the container. It is cheap defence in depth.

```dockerfile
CMD ["sh", "-c", "python manage.py migrate --noinput && python manage.py ensure_signing_key && gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 3 --access-logfile -"]
```
The start command does three things in order:
1. `migrate` brings the database schema up to date.
2. `ensure_signing_key` makes sure an RSA key exists (chapter 03).
3. **gunicorn** starts the production WSGI server with 3 worker *processes*. Django's `runserver` is single-threaded, not hardened, and for development only.
   - `--bind 0.0.0.0` listens on every interface, so other containers and your host can reach it. `127.0.0.1` would be reachable only from inside the container.
   - `--access-logfile -` writes access logs to stdout, which Docker collects.

`&&` means "only continue if the previous step succeeded". If migrations fail, the server never starts with a mismatched schema.

> ⚠️ Running migrations on start is fine with one replica. With several replicas starting together, they could race. In production you run migrations as a separate one-off job before rolling out.

---

## 3. Docker Compose

`docker-compose.yml` describes the **whole stack**. One command starts it all in the right order.

### 3.1 Networking and DNS
Compose creates a private network (`ticketing_default`). On it, **each service name is a hostname**. That is why settings say `DB_HOST=postgres` and `JWKS_URL=http://user-service:8000/...`. Inside the network every service listens on its own port 8000; there is no clash, because each container has its own IP.

### 3.2 Ports `"8001:8000"`
`HOST:CONTAINER`. Your laptop's port 8001 is forwarded to the container's port 8000. Other containers don't use 8001; they call `user-service:8000` directly.

### 3.3 Volumes
```yaml
volumes:
  - pgdata:/var/lib/postgresql/data                         # named volume
  - ./infra/postgres/init:/docker-entrypoint-initdb.d:ro    # bind mount, read-only
```
- A **named volume** (`pgdata`) is storage managed by Docker that **survives** `docker compose down`. Your data is gone only with `down -v`.
- A **bind mount** maps a folder from your laptop into the container. `:ro` makes it read-only.

### 3.4 Healthchecks and startup order
```yaml
postgres:
  healthcheck: { test: ["CMD-SHELL", "pg_isready -U $${POSTGRES_USER}"], interval: 5s, retries: 10 }
user-service:
  depends_on:
    postgres: { condition: service_healthy }
```
Plain `depends_on` only waits until the container has **started**. Postgres starts in under a second but accepts connections a few seconds later. `condition: service_healthy` waits until the healthcheck **passes**. Without it, `migrate` would crash with "connection refused" on the first boot.

`$$` escapes `$` in Compose files, so the shell inside the container expands `$POSTGRES_USER` instead of Compose.

The service healthcheck runs Python's `urllib` against `/health/live`, because `python:slim` has no `curl`.

### 3.5 YAML anchors and merge keys
```yaml
x-service-common: &service-common     # define an anchor
  restart: unless-stopped
  ...
user-service:
  <<: *service-common                 # merge all keys from the anchor
```
This avoids copying the same 15 lines into four services. Keys written explicitly after `<<:` **override** merged ones; `search-service` overrides `depends_on` to add Elasticsearch. Top-level keys starting with `x-` are ignored by Compose, so they're a safe place for anchors.

### 3.6 Variable substitution and `.env`
`${RABBITMQ_PASSWORD:-ticketing_pw}` means "use the variable if set, else the default". Compose automatically reads a `.env` file next to `docker-compose.yml`. So the stack works with zero setup, and you can override anything by copying `.env.example` to `.env`. `.env` is git-ignored because it may hold secrets.

### 3.7 Profiles
```yaml
kibana:
  profiles: [observability]
```
Kibana starts only with `docker compose --profile observability up`. It needs about 1 GB of RAM and isn't used until Phase 22.

### 3.8 `restart: unless-stopped`
If a service crashes, Docker restarts it, unless you stopped it yourself.

---

## 4. The infrastructure containers (what each is for, now and later)

| Container | Role today | Role later |
|---|---|---|
| **PostgreSQL 16** | Stores users, refresh tokens, signing keys | Events, bookings, seat inventory, outbox tables. **Source of truth for seat allocation.** |
| **Redis 7** | Rate-limit counters, refresh "replay" cache | Waiting room queue, admission tokens, caching, lock experiments, JWKS/revocation cache |
| **RabbitMQ 3.13** | Nothing yet; health check only | Domain events between services (Phase 7) |
| **Elasticsearch 8** | Nothing yet; Search's readiness check | Full-text search index (Phase 8) |
| **Kibana** | Optional | Viewing logs and indices (Phase 22) |

---

## 5. Database-per-service, enforced by PostgreSQL

`infra/postgres/init/01-create-databases.sql`:

```sql
CREATE ROLE user_svc LOGIN PASSWORD 'user_svc_pw' CREATEDB;
CREATE DATABASE users_db OWNER user_svc;
REVOKE CONNECT, TEMPORARY ON DATABASE users_db FROM PUBLIC;
```

**Concepts:**
- **Role** = a PostgreSQL user. `LOGIN` means it can connect.
- **OWNER** = this role can do anything inside `users_db`, such as creating tables.
- **`PUBLIC`** = a pseudo-role meaning "every role". By default PostgreSQL grants `CONNECT` on every database to `PUBLIC`, so any user could open any database. `REVOKE … FROM PUBLIC` removes that. Now only the owner (and superusers) can connect.
- **`CREATEDB`** lets the role create databases. We need it only because pytest creates `test_users_db`. In production you would remove it.

**Why enforce it in the database rather than by agreement?** Because "please don't query other services' tables" is broken the first time someone is in a hurry. We tested it:
```
psql -U booking_svc -d users_db  →  FATAL: permission denied for database "users_db"
```

**What breaks without data ownership:** services become coupled through the schema. Renaming a column in `users_db` would silently break Booking's queries, and you could no longer deploy or scale them independently.

**The `docker-entrypoint-initdb.d` gotcha:** the official Postgres image runs these scripts **only when the data directory is empty**, i.e. on first start. If you change the SQL later, it won't rerun. You must `docker compose down -v` (destroys the data) or apply the change manually.

---

## 6. Configuration: the 12-factor approach (`ticketing_common/env.py`)

**Principle:** the same image runs in dev, CI and production. Only **environment variables** change. Config never lives in code.

```python
def env(name, default=_MISSING):        # required unless a default is given
def env_bool(name, default=False):      # "1","true","yes","on" → True
def env_int(name, default):             # raises a clear error on "abc"
def env_list(name, default=""):         # "a, b,c" → ["a","b","c"]
```
`_MISSING = object()` is a **sentinel**: a unique object that means "no default was passed". We can't use `None` for that, because `None` might be a legitimate default.

Errors raise `ImproperlyConfigured`, so a typo crashes the service **at startup** with a clear message instead of failing on the first request.

---

## 7. Django settings, concept by concept (`config/settings.py`)

| Setting | Concept |
|---|---|
| `SECRET_KEY` | Signs Django's own data (sessions, password-reset tokens, CSRF). **Not** used for our JWTs. |
| Dev-secret guard | `if not DEBUG and SECRET_KEY == _DEV_SECRET: raise ImproperlyConfigured`. If someone deploys with defaults, the service refuses to start. A crash is better than a production system signing things with a key published on GitHub. |
| `DEBUG` | `True` shows detailed error pages with code and settings. Never enable it in production. |
| `ALLOWED_HOSTS` | Django rejects requests whose `Host` header isn't listed. This blocks Host-header injection, e.g. poisoned password-reset links. It includes `user-service` so other containers can call it by name. |
| `INSTALLED_APPS` | Apps whose models, migrations and commands Django loads. We include `django.contrib.auth` for password hashing and the base user class, but **not** `django.contrib.admin` or `sessions`: we have no HTML admin and no cookie sessions. |
| `MIDDLEWARE` | See section 8. |
| `DATABASES.CONN_MAX_AGE=60` | **Persistent connections**: reuse a DB connection for 60 s instead of opening one per request. A Postgres connection costs a TCP + TLS + auth handshake plus a server process. |
| `CONN_HEALTH_CHECKS=True` | Before reusing a persistent connection, check it's still alive. Without it, the first request after a DB restart fails on a dead connection. |
| `USE_TZ=True`, `TIME_ZONE="UTC"` | Store all datetimes in UTC and keep them timezone-aware. Mixing local and UTC times is a classic source of bugs, e.g. "expired" tokens that aren't. |
| `DEFAULT_AUTO_FIELD` | Primary key type for models that don't declare one. Our important models declare UUIDs explicitly. |
| `REST_FRAMEWORK` | DRF global config: error handler, renderers, default authentication and permission, pagination, throttle rates. |
| `LOGGING` | Everything goes to the console (stdout) and Docker collects it. JSON logs come in Phase 22. |

### `settings_test.py`
```python
os.environ.setdefault("DJANGO_DEBUG", "true")
from .settings import *
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
```
Tests import the normal settings and override a few things. The local-memory cache keeps tests from needing, or polluting, a real Redis. `pytest.ini` points to this module.

---

## 8. Middleware and request IDs (`ticketing_common/request_id.py`)

**Middleware** is code that wraps **every** request and response, like layers of an onion:

```
request ─► RequestIDMiddleware ─► SecurityMiddleware ─► CommonMiddleware ─► URL routing ─► view
response ◄────────────── (same layers in reverse) ◄──────────────────────────────────────────┘
```
Order matters. `RequestIDMiddleware` is **first**, so every later layer, including error handling, sees the ID.

**Why request IDs?** One user action may touch four services and dozens of log lines. If every log line carries the same ID, one search in Kibana shows the whole story. When Service A calls Service B, it forwards the header, which is how distributed tracing starts.

```python
_VALID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
request_id = incoming if _VALID.match(incoming) else uuid.uuid4().hex
```
**We validate the incoming header** because it ends up in logs. A header containing `\n2026-12-18 INFO admin logged in` would forge a log line (**log injection**). A 10 MB header would bloat log storage. Invalid IDs are replaced, not rejected, because tracing must never break a request.

```python
current_request_id: ContextVar = ContextVar("current_request_id", default=None)
token = current_request_id.set(request_id)
try:
    response = self.get_response(request)
finally:
    current_request_id.reset(token)
```
- **`ContextVar`** is a variable whose value is private to the current *execution context*. Code deep inside, like the error handler or (in Phase 7) the outbox writer, can call `get_request_id()` without the request being passed through every function.
- **Why not a global variable?** Gunicorn workers may handle requests on several threads (and Django can run async). A global would mix up IDs between concurrent requests. A ContextVar is per-request, and unlike `threading.local` it also works with async code.
- **`try/finally` + `reset(token)`** restores the previous value even if the view raises, so a stale ID can't leak into the next request on the same thread.

---

## 9. One error format everywhere (`ticketing_common/errors.py`)

Every error from every service looks like:
```json
{"error": {"code": "email_taken", "message": "An account with this email already exists.", "details": {}},
 "request_id": "df29d19b..."}
```

**Why a stable `code`?** Clients, tests, and later other services branch on `code`, never on `message`. Messages may be reworded or translated; codes are a contract.

**How DRF error handling works.** When a view raises an `APIException`, DRF calls the function named in `REST_FRAMEWORK["EXCEPTION_HANDLER"]`. Our handler:
1. Converts Django's `Http404` / `PermissionDenied` into DRF's `NotFound` / `PermissionDenied`. *(This was a real bug found by a test: `get_object_or_404` raises Django's `Http404`, DRF's default handler converts it internally but passes us the **original**, so our code returned `"error"` instead of `"not_found"`. It was fixed once, in the library, for all four services.)*
2. Calls DRF's default handler to get the status code and headers (e.g. `Retry-After` for 429, `WWW-Authenticate` for 401).
3. Rewrites the body into our shape.
4. **Unknown exceptions** (bugs) return `None` → Django's normal 500 handling. We never put stack traces in API responses, because they reveal file paths, library versions and sometimes data.

**`ApiError`** is our base class for domain errors:
```python
class EmailAlreadyRegistered(ApiError):
    status_code = 409; default_code = "email_taken"; default_detail = "An account with this email already exists."
```
Raise it anywhere and it becomes the right HTTP response. Business code never builds `Response` objects for errors.

---

## 10. Health checks: liveness vs readiness (`ticketing_common/health.py`)

Two endpoints, two different questions:

| | `/health/live` | `/health/ready` |
|---|---|---|
| Question | "Is the process able to answer at all?" | "Should traffic be sent to me right now?" |
| Checks dependencies? | **Never** | Yes |
| Who uses it | Docker / Kubernetes → **restart** the container if failing | Load balancer → **stop routing** to it if failing |

**Why liveness must never check dependencies:** imagine the database is down for 30 seconds. If liveness checked the DB, *every* replica would fail liveness, and the orchestrator would **restart all of them at once**. Restarts don't fix a database. You've turned a 30-second DB blip into a full outage plus a restart storm.

**Critical vs optional dependencies:**
```python
HEALTH_CHECKS = {"database": "critical", "redis": "optional", "rabbitmq": "optional"}
```
- **critical** down → `503 unavailable`, so traffic should stop.
- **optional** down → `200 degraded`. The service still works, just with reduced features. For the User Service, Redis down means no rate limiting, but login still works (chapter 02).
- The Search Service marks **Elasticsearch critical**: without it, it can't answer a single search.

**Details that matter:**
- **2-second timeouts** on every check. A health check that hangs is worse than one that fails.
- **Only the exception class name** is returned (`"error": "ConnectionRefusedError"`), not the message. Messages can contain hostnames or connection strings with passwords, and health endpoints are often public.
- **Latency per check** (`latency_ms`) shows a dependency that is "up but slow".

---

## 11. Line endings (`.gitattributes`)

Windows uses `CRLF` (`\r\n`), Linux uses `LF` (`\n`). Git on Windows may convert files to CRLF on checkout. A shell script with CRLF fails inside a Linux container with the baffling `/bin/sh^M: not found`. `.gitattributes` forces LF for `*.sh`, `*.sql`, `*.py` and Dockerfiles, whatever OS you're on.

---

## 12. The shared library as a Python package (`libs/ticketing_common/pyproject.toml`)

- **`pyproject.toml`** is the modern standard for describing a Python package: name, version, dependencies and build backend (setuptools).
- **`src/` layout**: the code lives in `src/ticketing_common/`, not at the root. You can't accidentally import the local folder instead of the *installed* package. Tests therefore exercise exactly what gets installed.
- Each Dockerfile runs `pip install /opt/libs/ticketing_common`, so the library is a normal dependency.
- **What may go in it:** code every service needs, with **no knowledge of any domain** (users, events, seats). Putting domain logic in a shared library would couple the services again through code.

---

## 13. CI (`.github/workflows/ci.yml`)

- **Matrix strategy**: one job per service, run in parallel. `fail-fast: false` means one broken service doesn't cancel the others, so you see every failure in one run.
- **Service container**: GitHub starts a real `postgres:16` next to the job. The tests run against PostgreSQL, not SQLite. This matters because `SELECT … FOR UPDATE`, partial indexes and check constraints behave differently or don't exist in SQLite.
- **`makemigrations --check --dry-run`** fails if you changed a model but forgot to create the migration. That bug otherwise only shows up when someone else deploys.
- **`docker compose config --quiet`** checks that the Compose file is valid.

---

## Self-check

1. Why do we `COPY requirements.txt` before `COPY . .` in the Dockerfile?
2. What's the difference between `depends_on: [postgres]` and `condition: service_healthy`?
3. Inside the Docker network, what URL does Booking use to reach the User Service, and why not `localhost:8001`?
4. You edited `01-create-databases.sql` and restarted. Nothing changed. Why, and what are your two options?
5. Why is `REVOKE CONNECT … FROM PUBLIC` necessary if each service has its own role?
6. Why must liveness never check the database? Describe the failure.
7. Why a `ContextVar` and not a module-level variable for the request ID?
8. What attack does validating `X-Request-ID` prevent?
9. Why do API errors carry a `code` as well as a `message`?
10. Why does CI test against PostgreSQL instead of SQLite?
