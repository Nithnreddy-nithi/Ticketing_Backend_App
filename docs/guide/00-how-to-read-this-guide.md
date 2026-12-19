# Learning Guide — Start Here

This guide explains **every concept used in the code built so far** (Phases 1–4). Each concept gets the same treatment:

> **What it is** → **Why we need it** → **Where it lives in our code** → **What breaks without it**

Read the chapters in order the first time. Later, use them as a reference when you reopen a file.

| Chapter | Covers | Main files |
|---|---|---|
| [01 — Infrastructure](01-infrastructure.md) | Monorepo, Docker, Compose, Postgres isolation, config, middleware, error format, health checks | `docker-compose.yml`, `services/*/Dockerfile`, `infra/`, `libs/ticketing_common/` |
| [02 — Accounts](02-accounts.md) | Custom user model, password hashing, serializers, services layer, race conditions, transactions, locks, permissions, throttling | `services/user_service/accounts/` |
| [03 — Tokens](03-tokens.md) | Authentication, JWT, RSA, JWKS, attacks, refresh rotation, reuse detection, revocation, signing keys, encryption at rest | `services/user_service/tokens/` |
| [04 — Testing](04-testing.md) | pytest, fixtures, test databases, concurrency tests, monkeypatching, mutation testing | `services/*/tests/` |
| [05 — One request, end to end](05-request-walkthrough.md) | Every layer a real request passes through, in order | all of the above |
| [06 — Glossary & self-check](06-glossary-and-self-check.md) | Quick definitions, 40 questions to test yourself | — |
| [07 — Decentralised auth (Phase 5)](07-decentralised-auth.md) | JWKS caching layers, rotation pickup, rate limiting, stale keys, back-off, single-flight, 401 vs 503, revocation, TokenUser, IDOR, secure by default | `libs/ticketing_auth/` |

## The project in one picture

```
                    ┌───────────────────────── your laptop (Docker Desktop) ─────────────────────────┐
  PowerShell /      │                                                                                │
  Postman /   ──►   │  user-service :8001   event-service :8002   search-service :8003   booking :8004 │
  Locust            │       │  ▲                    │                     │                    │     │
                    │       │  └── JWKS (public keys, cached) ──────────────┴────────────────────┘     │
                    │       ▼                                                                         │
                    │  postgres :5432  (users_db │ events_db │ search_db │ booking_db — 4 isolated)   │
                    │  redis :6379   rabbitmq :5672/:15672   elasticsearch :9200   kibana :5601       │
                    └────────────────────────────────────────────────────────────────────────────────┘
```

**What is real today:**
- The **User Service** is complete: accounts, passwords, roles, tokens and keys.
- The other three services **verify tokens themselves** (Phase 5), with no call to the User Service per request. They have no business logic yet.

## How to study with this guide

1. Open the file named in each section **next to** the guide and read the code while you read the explanation.
2. Run the related test, e.g. `docker compose exec user-service pytest -q tests/test_refresh.py -k two_tabs`. Then break the code on purpose and watch the test fail. This is the fastest way to really understand a concept.
3. Answer the self-check questions at the end of each chapter without looking back.
