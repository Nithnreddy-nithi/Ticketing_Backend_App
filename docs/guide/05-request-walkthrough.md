# 05 · One Request, Step by Step

Let's follow two real requests.

---

## Request 1: logging in

```powershell
Invoke-RestMethod -Method Post http://localhost:8001/api/v1/auth/login `
  -ContentType 'application/json' -Body '{"email":"alice@example.com","password":"Str0ng-Passw0rd!"}'
```

1. **Laptop → container.** Port 8001 on your laptop goes to the User Service container.
2. **gunicorn** (the web server) passes it to Django.
3. **Middleware** gives it a request ID and checks the hostname.
4. **URL** `/api/v1/auth/login` → `LoginView`.
5. **Rate limit:** has this IP tried more than 10 times this minute? No → continue.
6. **Check the input:** valid email? password not too long?
7. **Check the password:** find Alice, run Argon2. ✔
8. **Make tokens:** save the refresh token's hash; sign the access token with the private key.
9. **Reply** with both tokens, plus the request ID header.

---

## Request 2: "who am I?" with a token

```powershell
Invoke-RestMethod http://localhost:8001/api/v1/users/me -Headers @{Authorization="Bearer $token"}
```

1–4. Same as above, to `MeView`.
5. **Read the token** from the `Authorization` header.
6. **Check it:**
   - Which key? (`kid`) → get the public key
   - Signature OK?
   - Made by us (`iss`)? For us (`aud`)?
   - Not expired?
7. **Check the user:** still active? Token newer than `tokens_valid_after`?
8. ✔ → `request.user = Alice` → reply with her profile.

### When it goes wrong

| Problem | Answer |
|---|---|
| No token | 401 `not_authenticated` |
| Expired | 401 `token_expired` → the app should refresh |
| Edited by hand | 401 `token_invalid` |
| Password changed since | 401 `token_revoked` |
| Account blocked | 401 `user_inactive` |

---

## In Event / Booking (Phase 5)

Same flow, with **two differences**:
1. The public key comes from a **saved copy**, not a database.
2. There's **no user lookup**. Everything comes from the token itself.

That's why they work even when the User Service is switched off. See chapter 07.
