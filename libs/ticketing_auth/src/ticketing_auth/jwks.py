"""JWKS client: fetch, cache and serve the User Service's public keys.

Design goals, in priority order:
  1. Normal requests make ZERO network calls (keys come from memory).
  2. A key rotation is picked up automatically (unknown kid -> one refetch).
  3. The User Service being down does not break authentication (stale keys
     keep working for JWKS_STALE_SECONDS), and does not slow every request
     down by a connect timeout either (failed fetches back off).
  4. Forged tokens with random kids cannot make us hammer the User Service
     (unknown-kid refetches are rate-limited per process).
  5. A freshly started container can authenticate even while the User
     Service is down (last good JWKS is shared through the Django cache/Redis).

Cache layers:
    per-process memory (_Snapshot)  ->  shared Django cache "auth:jwks"  ->  HTTP GET JWKS_URL
    fastest, private per worker         survives restarts, shared            source of truth
"""

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

import jwt
from django.core.cache import caches

from .app_settings import auth_setting

logger = logging.getLogger(__name__)
SHARED_CACHE_KEY = "auth:jwks"
_MAX_AGE = re.compile(r"max-age=(\d+)")


class JWKSFetchError(Exception):
    """One HTTP fetch failed (network, HTTP status, bad JSON)."""


class JWKSUnavailable(Exception):
    """No usable keys at all: fetch failed and no stale copy is young enough."""


@dataclass
class _Snapshot:
    raw: dict                       # the JWKS document as fetched (for sharing)
    fetched_at: float
    fresh_until: float
    keys: dict = field(default_factory=dict)   # kid -> public key object

    @classmethod
    def build(cls, raw: dict, fetched_at: float, fresh_until: float) -> "_Snapshot":
        keys = {}
        for jwk in raw.get("keys", []):
            # Only RSA signing keys for algorithms we accept; skip anything else
            # instead of failing the whole set (a future EC key must not break us).
            if jwk.get("kty") != "RSA" or jwk.get("use", "sig") != "sig" or not jwk.get("kid"):
                continue
            if jwk.get("alg") and jwk["alg"] not in auth_setting("ALGORITHMS"):
                continue
            try:
                keys[jwk["kid"]] = jwt.PyJWK(jwk).key
            except jwt.PyJWKError:
                logger.warning("ignoring malformed JWK", extra={"kid": jwk.get("kid")})
        return cls(raw=raw, fetched_at=fetched_at, fresh_until=fresh_until, keys=keys)


class JWKSClient:
    def __init__(self, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()        # single-flight: one fetch at a time per process
        self._snapshot: _Snapshot | None = None
        # Two DIFFERENT timers (mixing them was a bug caught by the tests):
        self._backoff_until = float("-inf")  # after a FAILED fetch: don't retry before this
        self._last_forced = float("-inf")    # last unknown-kid refetch: rate limit forged kids

    # ------------------------------------------------------------ public API
    def get_key(self, kid: str):
        """Public key for `kid`, or None if the User Service does not publish it.

        Raises JWKSUnavailable only when we have no usable keys at all.
        """
        snapshot = self._usable_snapshot()
        if kid in snapshot.keys:
            return snapshot.keys[kid]
        # Unknown kid: a rotation we haven't seen yet, or a forged token.
        # Refetch, but at most once per JWKS_MIN_REFETCH_SECONDS.
        if self._may_force():
            try:
                snapshot = self._refresh(force=True)
            except JWKSFetchError:
                return None
        return snapshot.keys.get(kid)

    def clear(self):
        with self._lock:
            self._snapshot = None
            self._backoff_until = float("-inf")
            self._last_forced = float("-inf")

    # ------------------------------------------------------------ internals
    def _backing_off(self) -> bool:
        return self._clock() < self._backoff_until

    def _may_force(self) -> bool:
        interval = auth_setting("JWKS_MIN_REFETCH_SECONDS")
        return not self._backing_off() and self._clock() - self._last_forced >= interval

    def _usable_snapshot(self) -> _Snapshot:
        now = self._clock()
        snap = self._snapshot
        if snap is not None and now < snap.fresh_until:
            return snap                                    # fast path: no I/O, no lock

        shared = self._load_shared()
        if shared is not None and now < shared.fresh_until:
            self._snapshot = shared                        # another worker refreshed for us
            return shared

        try:
            # _refresh takes the lock. If another thread is already fetching,
            # we WAIT for its result instead of failing or fetching again.
            return self._refresh(force=False)
        except JWKSFetchError:
            logger.warning("JWKS refresh failed or backing off; trying stale keys", exc_info=True)

        best = max(
            (s for s in (self._snapshot, shared) if s is not None), key=lambda s: s.fetched_at, default=None
        )
        if best is not None and now < best.fresh_until + auth_setting("JWKS_STALE_SECONDS"):
            self._snapshot = best
            return best
        raise JWKSUnavailable("no JWKS available and the User Service is unreachable")

    def _refresh(self, *, force: bool) -> _Snapshot:
        started = self._clock()
        with self._lock:
            snap = self._snapshot
            # Double-checked locking: someone fetched while we waited -> reuse it.
            if snap is not None and snap.fetched_at >= started - 0.001 and not force:
                return snap
            if not force and snap is not None and self._clock() < snap.fresh_until:
                return snap
            if force and not self._may_force():
                raise JWKSFetchError("unknown-kid refetch rate-limited")
            if self._backing_off():
                # A fetch failed moments ago. Paying another connect timeout
                # on EVERY request while the User Service is down would turn
                # its outage into a latency outage for us. Serve stale instead.
                raise JWKSFetchError("backing off after a failed fetch")

            if force:
                self._last_forced = self._clock()
            try:
                raw, ttl = self._fetch()
            except JWKSFetchError:
                self._backoff_until = self._clock() + auth_setting("JWKS_MIN_REFETCH_SECONDS")
                raise
            now = self._clock()
            new = _Snapshot.build(raw, fetched_at=now, fresh_until=now + ttl)
            self._snapshot = new
            self._backoff_until = float("-inf")
            # Any successful fetch also counts for the unknown-kid limit: a kid
            # missing from a JWKS fetched seconds ago is not a fresh rotation.
            self._last_forced = max(self._last_forced, now)
            self._store_shared(new)
            logger.info("JWKS refreshed", extra={"kids": sorted(new.keys)})
            return new

    def _fetch(self) -> tuple[dict, float]:
        url = auth_setting("JWKS_URL")
        try:
            with urllib.request.urlopen(url, timeout=auth_setting("JWKS_HTTP_TIMEOUT_SECONDS")) as resp:  # noqa: S310
                body = resp.read(1_000_000)        # a JWKS is a few KB; cap what we accept
                cache_control = resp.headers.get("Cache-Control", "")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise JWKSFetchError(f"GET {url} failed: {type(exc).__name__}") from exc
        try:
            raw = json.loads(body)
            if not isinstance(raw.get("keys"), list):
                raise ValueError("no 'keys' list")
        except (ValueError, AttributeError) as exc:
            raise JWKSFetchError("JWKS response is not valid JSON") from exc

        ttl = float(auth_setting("JWKS_CACHE_SECONDS"))
        if match := _MAX_AGE.search(cache_control):
            ttl = min(ttl, float(match.group(1)))   # the publisher may ask for shorter, never longer
        return raw, ttl

    # shared cache (Redis in Docker): best-effort, never fatal
    def _cache(self):
        return caches[auth_setting("CACHE_ALIAS")]

    def _load_shared(self) -> _Snapshot | None:
        try:
            data = self._cache().get(SHARED_CACHE_KEY)
        except Exception:  # noqa: BLE001
            logger.warning("shared JWKS cache unavailable", exc_info=True)
            return None
        if not data:
            return None
        return _Snapshot.build(data["raw"], data["fetched_at"], data["fresh_until"])

    def _store_shared(self, snap: _Snapshot) -> None:
        payload = {"raw": snap.raw, "fetched_at": snap.fetched_at, "fresh_until": snap.fresh_until}
        timeout = (snap.fresh_until - snap.fetched_at) + auth_setting("JWKS_STALE_SECONDS")
        try:
            self._cache().set(SHARED_CACHE_KEY, payload, timeout=int(timeout))
        except Exception:  # noqa: BLE001
            logger.warning("could not store JWKS in shared cache", exc_info=True)


# One client per process. Gunicorn workers are separate processes, so each
# worker has its own memory cache; the shared cache links them.
_client: JWKSClient | None = None
_client_lock = threading.Lock()


def get_jwks_client() -> JWKSClient:
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = JWKSClient()
    return _client


def set_jwks_client(client: JWKSClient | None) -> None:
    """Tests replace the process-wide client (e.g. one with a fake clock)."""
    global _client
    _client = client
