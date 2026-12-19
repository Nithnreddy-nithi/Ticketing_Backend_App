# API Contracts (planned)

Status: **User Service implemented (Phases 3–4). `whoami` on every other service (Phase 5). Everything else is planned.** The implementing phase is shown in brackets. All endpoints are under `/api/v1` unless noted. Errors use a single shape:

```json
{ "error": { "code": "seat_unavailable", "message": "2 of 3 seats are no longer available", "details": {...} }, "request_id": "..." }
```

Auth legend: **anon** · **any** (any valid token) · **cust** · **org** · **admin** · **own** (organizer owns the resource; admin always allowed)

## User Service (:8001)
| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/auth/register` | anon | Create a customer account [3] ✅ |
| POST | `/auth/login` | anon | Get access + refresh token [4] ✅ |
| POST | `/auth/refresh` | anon (refresh token in body) | Rotate the refresh token, get a new access token [4] ✅ |
| POST | `/auth/logout` | anon (refresh token in body) | Revoke that refresh family. Works with an expired access token. Idempotent. [4] ✅ |
| POST | `/auth/logout-all` | any | Revoke all families + publish cut-off [4/7] ✅ |
| GET | `/.well-known/jwks.json` (root, not /api/v1) | anon | Public signing keys [4] ✅ |
| GET / PATCH | `/users/me` | any | View / update own profile [3] ✅ |
| POST | `/users/me/password` | any | Change password; revokes sessions [3/4] ✅ |
| GET | `/admin/users` | admin | List / filter users [3] ✅ |
| PATCH | `/admin/users/{id}` | admin | Activate / deactivate [3] ✅ |
| PATCH | `/admin/users/{id}/role` | admin | Change role [3] ✅ |
| GET | `/admin/signing-keys` | admin | List keys (no private material) [4] ✅ |
| POST | `/admin/signing-keys` | admin | `{"action":"generate"\|"activate"\|"prune","force":false}` [4] ✅ |

## Event Service (:8002)
| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/categories` | anon | List categories [6] |
| POST | `/categories` | admin | Create a category [6] |
| POST | `/venues` | org | Create a venue + layout [6] |
| GET | `/venues/{id}` | anon | Venue details [6] |
| POST | `/events` | org | Create a draft event [6] |
| GET | `/events` | org/admin | Own events (admin: all), any status [6] |
| GET | `/events/{id}` | anon (published) / own (draft) | Event details [6] |
| PATCH | `/events/{id}` | own | Update a draft or published event's descriptive fields [6] |
| POST | `/events/{id}/publish` | own | Publish → `event.published` [6/7] |
| POST | `/events/{id}/cancel` | own | Cancel → `event.cancelled` (cascades to shows) [6/7] |
| POST | `/events/{id}/shows` | own | Schedule a show with prices [6] |
| POST | `/shows/{id}/publish` | own | → `show.published` (with layout) [6/7] |
| POST | `/shows/{id}/cancel` | own | → `show.cancelled` [6/7] |

## Search Service (:8003)
| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/search?q=&city=&category=&date_from=&date_to=&price_min=&price_max=&sort=&page_size=&search_after=` | anon | Full-text search with filters [8/9] |
| GET | `/autocomplete?q=` | anon | Suggestions [9] |
| POST | `/admin/reindex` | admin | Rebuild into a new index + alias swap [9] |
| POST | `/admin/reconcile` | admin | Compare against source and repair [9/20] |

## Booking Service (:8004)
| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/shows/{id}/availability` | anon | Counts per section/category [11] |
| GET | `/shows/{id}/seats?section=` | anon | Seat map for a section [11] |
| POST | `/shows/{id}/queue` | cust | Join the waiting room [18] |
| GET | `/shows/{id}/queue/status` | cust | Position / admission token [18] |
| POST | `/holds` | cust (+ admission token if high demand) | Hold seats; `Idempotency-Key` [13/16] |
| DELETE | `/holds/{id}` | cust (owner) | Release a hold early [13] |
| POST | `/holds/{id}/confirm` | cust (owner) | Simulated payment → booking; `Idempotency-Key` [15/16] |
| GET | `/bookings` | cust | Own bookings [15] |
| POST | `/bookings/{id}/cancel` | cust (owner) | Cancel, release seats [15] |
| GET | `/admin/shows/{id}/bookings` | own/admin ² | Bookings for a show [15] |
| POST | `/admin/reconcile` | admin | Inventory reconciliation [20] |

² Booking does not know show ownership, because ownership lives in the Event Service. Phase 10 decides between copying `organizer_id` into `ShowInventory` from `show.published` (preferred, since it is already in the event) and limiting this endpoint to admins.

## Auth diagnostics (Event, Search, Booking) ✅
| GET | `/api/v1/auth/whoami` | any | Identity as THIS service sees it (`id`, `role`, token `jti/iat/exp`), verified locally from the cached JWKS [5] |

401 codes: `not_authenticated`, `token_invalid`, `token_expired`, `token_malformed`, `token_revoked`. **503 `auth_unavailable`**: keys can't be obtained; the client should keep its token and retry.

## Health (all services) ✅
`GET /health/live` (process up; never checks dependencies) · `GET /health/ready` (dependencies; 503 only when a *critical* one is down, `degraded` when an optional one is) [2]

✅ = implemented. The `logout-all` event publication lands in Phase 7.
