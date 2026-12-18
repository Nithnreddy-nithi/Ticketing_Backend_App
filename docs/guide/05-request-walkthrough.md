# Chapter 05 — One Request, End to End

Follow two real requests through **every layer** of the code. Keep the files open as you read.

---

## Request A: `POST /api/v1/auth/login`

```
PowerShell
  Invoke-RestMethod -Method Post http://localhost:8001/api/v1/auth/login -Body '{"email":"Alice@Example.com","password":"Str0ng-Passw0rd!"}'
```

**1. Network.** Your laptop's port **8001** → Docker port mapping (`"8001:8000"`) → container `user-service`, port 8000.

**2. gunicorn.** The master process hands the connection to one of 3 **worker processes**, which converts the HTTP bytes into a WSGI call into Django (`config/wsgi.py → application`).

**3. Middleware, in order** (`settings.MIDDLEWARE`):
- `RequestIDMiddleware`: no `X-Request-ID` header, so it generates `df29d1…`, stores it in the **ContextVar** and will add it to the response.
- `SecurityMiddleware`: security headers.
- `CommonMiddleware`: checks `Host` against `ALLOWED_HOSTS` (`localhost` ✔).

**4. URL routing** (`config/urls.py` → `tokens/urls.py`): `api/v1/` + `auth/login` → `LoginView`.

**5. DRF `APIView.dispatch`:**
- Parses the body with `JSONParser` → `request.data = {"email": "Alice@Example.com", "password": "…"}`.
- Authentication: `authentication_classes = []` → none, so any `Authorization` header is ignored.
- Permission: `AllowAny` ✔.
- Throttle: `FailOpenScopedRateThrottle`, scope `login`. Cache key `throttle_login_<your IP>`; Redis holds 0 timestamps → allowed, timestamp appended.

**6. `LoginView.post`:**
- `LoginSerializer` validates the email format and password length (≤ 128).
- `authenticate(request, email=…, password=…)` → `ModelBackend`:
  - `User.objects.get_by_natural_key("Alice@Example.com")` → normalised → `SELECT … FROM users WHERE email = 'alice@example.com'`
  - `user.check_password(…)` → Argon2id verify (~100 ms of CPU, ~100 MB of RAM)
  - `user_can_authenticate` → `is_active` ✔

**7. `issue_token_pair(user, meta)`** (`tokens/refresh.py`):
- `secrets.token_urlsafe(32)` → raw refresh token
- `INSERT INTO refresh_tokens (family_id=<new uuid>, token_hash=sha256(raw), expires_at=now+14d, user_agent, ip)`
- `issue_access_token(user)` (`tokens/access.py`):
  - `get_active_signing_key()` → `SELECT … FROM signing_keys WHERE status='active'` → Fernet-decrypt + parse (cached by `lru_cache` after the first call)
  - build claims `{iss, aud, sub, role, jti, iat, exp}`, header `{kid}`
  - `jwt.encode(…, algorithm="RS256")` → RSA-sign the SHA-256 hash of header + payload

**8. Response.** `update_last_login` → `UPDATE users SET last_login=…`. `Response(pair.as_dict())` → `JSONRenderer` → middleware adds `X-Request-ID` → gunicorn writes the bytes and an access-log line to stdout → `docker compose logs user-service`.

---

## Request B: `GET /api/v1/users/me` with `Authorization: Bearer eyJ…`

Steps 1–4 are the same. Then:

**5. DRF authentication** (`tokens/authentication.py`, the default from `REST_FRAMEWORK`):
- Header split → `[b"Bearer", b"eyJ…"]` ✔
- `decode_access_token`:
  1. `get_unverified_header` → `kid = 20261217-ddccfa6d`
  2. `get_public_key(kid)` → `SELECT public_key_pem FROM signing_keys WHERE kid=… AND status IN (next, active, retired)` → parsed (cached)
  3. `jwt.decode(algorithms=["RS256"], audience, issuer, leeway=30, require=[…])` → signature ✔, `exp` ✔, `iss`/`aud` ✔
- `SELECT … FROM users WHERE id = <sub>` → `is_active` ✔
- `iat (1797528117) < tokens_valid_after?` → it's `NULL`, so ✔
- `request.user = <User alice>`, `request.auth = claims`

**6. Permission:** `IsAuthenticated` ✔. **Throttle:** none on this view.

**7. `MeView.get`** → `get_object()` returns `request.user` → `UserSerializer` → JSON.

### What if the token were bad?
| Situation | Where it stops | Response |
|---|---|---|
| No header | permission `IsAuthenticated` | 401 `not_authenticated` + `WWW-Authenticate: Bearer` |
| Expired | `jwt.decode` → `ExpiredSignatureError` | 401 `token_expired` → client calls `/auth/refresh` |
| Role edited by hand | signature mismatch | 401 `token_invalid` |
| `alg: none` / HS256 | `algorithms=["RS256"]` | 401 `token_invalid` |
| Password changed since login | `iat < tokens_valid_after` | 401 `token_revoked` |
| Account deactivated | `is_active` false | 401 `user_inactive` |

Each error passes through `api_exception_handler` → `{"error": {...}, "request_id": "..."}`.

---

## How this changes in Phase 5 (preview)

In Event, Search and Booking, step 5 will differ in exactly two ways:
1. The public key comes from a **cached JWKS** downloaded from `http://user-service:8000/.well-known/jwks.json`, not from a database.
2. There is **no user lookup**. `request.user` is built from the claims (`id = sub`, `role = role`), and revocation is checked against a Redis key filled by events.

That's what "decentralised verification" means in code.
