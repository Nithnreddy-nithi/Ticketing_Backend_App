# Chapter 06 — Glossary & Final Self-Check

## Glossary

| Term | Meaning in this project |
|---|---|
| **Access token** | 5-minute RS256 JWT sent on every request |
| **ACID** | Atomicity, Consistency, Isolation, Durability: the guarantees of a database transaction |
| **Argon2id** | Memory-hard password hashing algorithm; our default hasher |
| **Atomic / `transaction.atomic`** | All statements commit together or roll back together |
| **base64url** | URL-safe base64 without padding; used by JWT. An encoding, **not** encryption |
| **Bind mount** | A laptop folder mapped into a container |
| **Build context** | The folder sent to Docker when building; `COPY` can only read inside it |
| **Check-then-act / TOCTOU** | A race where a condition changes between checking and acting |
| **CHECK constraint** | A rule PostgreSQL enforces on every write |
| **Claim** | A field in a JWT payload (`sub`, `role`, `exp`, …) |
| **ContextVar** | A per-request (per-execution-context) variable; holds the request ID |
| **Critical / optional dependency** | Whether its failure makes the service not-ready (503) or just degraded (200) |
| **Cut-off (`tokens_valid_after`)** | Tokens issued before it are rejected |
| **Decentralised verification** | Each service checks tokens itself with public keys |
| **Defence in depth** | Several independent protections, so one failure isn't fatal |
| **Enumeration** | Discovering valid IDs or emails by probing responses or timing |
| **Fail-open / fail-closed** | On dependency failure: allow (open) or deny (closed) |
| **Family (refresh)** | All refresh tokens descended from one login |
| **Fernet** | Authenticated symmetric encryption; protects private keys at rest |
| **Fixture** | A pytest function that prepares test prerequisites |
| **Healthcheck (Compose)** | A command Docker runs to decide whether a container is healthy |
| **Idempotent** | Doing it twice has the same effect as once |
| **IntegrityError** | Raised when a DB constraint (UNIQUE, CHECK, FK) is violated |
| **JWKS** | JSON list of public keys at `/.well-known/jwks.json` |
| **JWT** | `header.payload.signature`, a signed, self-contained token |
| **`kid`** | Key ID in the JWT header; selects the verifying key |
| **Layer caching** | Docker reuses unchanged build steps |
| **Leeway** | Allowed clock skew when checking `exp` (30 s) |
| **Liveness / readiness** | "Restart me?" vs "send me traffic?" |
| **Lost update** | Two writers overwrite each other; prevented with row locks |
| **Mass assignment** | Client sets fields it shouldn't (`role`); prevented by explicit serializer fields |
| **Middleware** | Code wrapping every request and response |
| **Mutation testing** | Planting bugs to check that tests catch them |
| **Named volume** | Docker-managed persistent storage |
| **Opaque token** | Random string with no meaning except a DB row |
| **Partial unique index** | Uniqueness only among rows matching a `WHERE` |
| **PEM / PKCS#8** | Text format and structure for keys |
| **Profile (Compose)** | Optional services started only on request |
| **RS256** | RSA signature with SHA-256; private signs, public verifies |
| **Refresh rotation** | Each refresh consumes the token and issues a successor |
| **Replay cache / grace window** | 10 s Redis entry that returns the same pair to a concurrent second refresh |
| **Reuse detection** | A consumed refresh token presented again → revoke the family |
| **Row lock (`SELECT … FOR UPDATE`)** | Other transactions wait to lock the same row until commit |
| **Salt** | Random per-password value so equal passwords hash differently |
| **Savepoint** | A rollback point inside a transaction (nested `atomic`) |
| **Sentinel** | Unique object meaning "not provided" (`_MISSING`) |
| **Serializer (DRF)** | Validates input, formats output |
| **Service layer** | Functions holding business rules, called by views or commands |
| **Sliding window log** | DRF's throttle algorithm: a list of recent timestamps per client |
| **Throttling** | Rate limiting (429 + `Retry-After`) |
| **Timing attack** | Learning secrets from how long responses take |
| **UUID** | 128-bit random identifier; our user IDs |

---

## Final self-check (answer without looking, then verify in the chapters)

**Infrastructure**
1. What does `"8001:8000"` mean, and which number do other containers use?
2. Why does `migrate` not crash on first boot even though Postgres starts slowly?
3. What makes cross-service database queries fail with a permission error?
4. Why does `/health/ready` return 200 when RabbitMQ is down for the User Service, but 503 for Search when Elasticsearch is down?
5. Why are CRLF line endings dangerous for files used in containers?

**Accounts**
6. Why UUID primary keys?
7. Where are Argon2's parameters stored, and why does that matter?
8. How would you make "no double booking" impossible using the same idea that makes duplicate registration impossible?
9. Why are business rules in `services.py` rather than views?
10. Which anomaly does `select_for_update` prevent in `change_role`?

**Tokens**
11. Name every check `decode_access_token` performs, in order.
12. Why can't the Booking Service mint tokens even after being hacked?
13. Two tabs refresh at once. Explain all three mechanisms that make this safe: lock, replay entry, write-before-commit.
14. Why is `raise` placed after the `with transaction.atomic()` block in `rotate_refresh_token`?
15. A user changes their password and logs in within the same second. Why does the new token work?
16. Describe the five steps of a safe key rotation and which two the code enforces.
17. What happens if two containers start with an empty `signing_keys` table?

**Testing**
18. Why do concurrency tests need committed transactions?
19. How do you prove that a test really guards against a bug?
20. What's the difference between `monkeypatch` and the `settings` fixture?

**Design judgement** (no single right answer; argue both sides)
21. Should logout instantly kill the access token too? What would it cost?
22. Should rate limiting fail open or closed for an admin-only endpoint?
23. Is a 10-second refresh grace window too long? Too short?
24. When would you move signing keys out of PostgreSQL into a KMS?
