# API Contracts (planned)

Status: **User Service (Phases 3–4), `whoami` everywhere (Phase 5), Event Service (Phase 6) implemented. Search and Booking endpoints are planned.** The implementing phase is shown in brackets. All endpoints are under `/api/v1` unless noted. Errors use a single shape:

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
| GET | `/categories` | anon | List categories ✅ |
| POST | `/categories` | admin | Create a category (409 `category_exists`) ✅ |
| GET | `/venues` | org/admin | Own venues (admin: all), paginated ✅ |
| POST | `/venues` | org/admin | Create a venue + layout in one transaction (422 `capacity_too_large`) ✅ |
| GET | `/venues/{id}` | anon | Venue details incl. compact layout ✅ |
| POST | `/events` | org/admin | Create a draft event; owner = caller ✅ |
| GET | `/events?status=` | org/admin | Own events (admin: all), any status ✅ |
| GET | `/events/{id}` | anon for non-draft; owner/admin for draft (others get 404) ✅ |
| PATCH | `/events/{id}` | own | Body must include `version` (optimistic locking; 409 `version_conflict`) ✅ |
| POST | `/events/{id}/publish` | own | draft → published; idempotent ✅ (event emission: Phase 7) |
| POST | `/events/{id}/cancel` | own | Cancels the event **and all its shows** atomically; idempotent ✅ |
| GET | `/events/{id}/shows` | anon (published shows) / owner (all) ✅ |
| POST | `/events/{id}/shows` | own | Draft show with prices (422 `venue_not_owned`, `show_in_past`, `unknown_price_category`) ✅ |
| GET | `/shows/{id}` | anon for public, owner for drafts ✅ |
| PATCH | `/shows/{id}` | own | Draft only; `version` required; may replace prices ✅ |
| POST | `/shows/{id}/publish` | own | 422 `event_not_published` / `prices_incomplete` / `show_in_past`; 409 `venue_double_booked` ✅ |
| POST | `/shows/{id}/cancel` | own | Idempotent ✅ |

## Search Service (:8003)
| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/api/v1/search?q=&city=&category=&limit=&offset=` ✅ | anon | Full-text search over future published shows [8] |
| GET | `…&date_from=&date_to=&price_min=&price_max=&sort=&search_after=` | anon | More filters, sorting, deep paging [9] |
| GET | `/autocomplete?q=` | anon | Suggestions [9] |
| POST | `/admin/reindex` | admin | Rebuild into a new index + alias swap [9] |
| POST | `/admin/reconcile` | admin | Compare against source and repair [9/20] |

`GET /api/v1/search` (Phase 8):
- `q`: optional, ≤ 200 chars. Matches title (×3), performer (×2), venue name and description, with typo tolerance. Every word must match.
- `city`, `category`: exact, case-insensitive.
- `limit`: 1–100 (default 20). `offset`: ≥ 0. `offset + limit` must be ≤ 10,000, otherwise 400 `validation_error`.
- Response: `{count, limit, offset, took_ms, results:[{show_id, event_id, title, performer, category, venue{name, city}, starts_at, ends_at, price_from, currency, high_demand, score}]}`.
- If Elasticsearch is unreachable: 503 `search_unavailable`.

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
