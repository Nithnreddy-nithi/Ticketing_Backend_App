"""JWKS caching behaviour: the heart of 'no per-request call to the User Service'."""

import threading

import pytest
from django.core.cache import cache

from ticketing_auth.jwks import JWKSClient, JWKSUnavailable, set_jwks_client
from ticketing_auth.testing import fake_jwks


def test_keys_are_fetched_once_and_then_served_from_memory(jwks_server, jwks_client):
    jwks_server.jwks = fake_jwks("k1")
    for _ in range(100):
        assert jwks_client.get_key("k1") is not None
    assert jwks_server.hits == 1


def test_cache_expires_and_refetches(jwks_server, jwks_client, clock):
    jwks_server.jwks = fake_jwks("k1")
    jwks_client.get_key("k1")
    clock.advance(301)  # default JWKS_CACHE_SECONDS = 300
    jwks_client.get_key("k1")
    assert jwks_server.hits == 2


def test_publisher_cache_control_can_shorten_but_not_extend_ttl(jwks_server, jwks_client, clock):
    jwks_server.jwks = fake_jwks("k1")
    jwks_server.cache_control = "public, max-age=10"
    jwks_client.get_key("k1")
    clock.advance(11)
    jwks_client.get_key("k1")
    assert jwks_server.hits == 2

    jwks_server.cache_control = "public, max-age=99999"
    clock.advance(301)
    jwks_client.get_key("k1")
    hits = jwks_server.hits
    clock.advance(301)  # our 300 s cap still applies
    jwks_client.get_key("k1")
    assert jwks_server.hits == hits + 1


def test_unknown_kid_triggers_one_refetch_and_picks_up_rotated_key(jwks_server, jwks_client, clock):
    jwks_server.jwks = fake_jwks("k1")
    jwks_client.get_key("k1")
    clock.advance(61)                          # past the refetch rate limit
    jwks_server.jwks = fake_jwks("k1", "k2")   # User Service rotated
    assert jwks_client.get_key("k2") is not None
    assert jwks_server.hits == 2


def test_unknown_kid_refetch_is_rate_limited(jwks_server, jwks_client, clock):
    """Forged tokens with random kids must not turn us into a DoS cannon."""
    jwks_server.jwks = fake_jwks("k1")
    jwks_client.get_key("k1")
    for i in range(50):
        assert jwks_client.get_key(f"forged-{i}") is None
    assert jwks_server.hits == 1               # zero extra fetches within 60 s
    clock.advance(61)
    jwks_client.get_key("forged-x")
    assert jwks_server.hits == 2               # one more, then limited again


def test_user_service_down_with_fresh_cache_costs_nothing(jwks_server, jwks_client, clock):
    jwks_server.jwks = fake_jwks("k1")
    jwks_client.get_key("k1")
    jwks_server.up = False
    clock.advance(200)
    assert jwks_client.get_key("k1") is not None
    assert jwks_server.hits == 1


def test_user_service_down_with_stale_cache_serves_stale_and_backs_off(jwks_server, jwks_client, clock):
    jwks_server.jwks = fake_jwks("k1")
    jwks_client.get_key("k1")
    jwks_server.up = False
    clock.advance(301)                         # cache now stale
    assert jwks_client.get_key("k1") is not None   # 1 failed attempt, stale served
    hits = jwks_server.hits
    for _ in range(20):                        # within back-off: no attempts, no timeouts paid
        clock.advance(1)
        assert jwks_client.get_key("k1") is not None
    assert jwks_server.hits == hits
    clock.advance(60)
    jwks_client.get_key("k1")
    assert jwks_server.hits == hits + 1        # retried once after back-off


def test_beyond_stale_window_fails_closed(jwks_server, jwks_client, clock):
    jwks_server.jwks = fake_jwks("k1")
    jwks_client.get_key("k1")
    jwks_server.up = False
    cache.clear()                              # no shared copy either
    clock.advance(300 + 6 * 3600 + 1)
    with pytest.raises(JWKSUnavailable):
        jwks_client.get_key("k1")


def test_cold_start_while_user_service_down_uses_shared_cache(jwks_server, auth_config, clock):
    """Worker A fetched earlier and stored the JWKS in Redis. Worker B starts
    fresh (empty memory) while the User Service is down: it still works."""
    jwks_server.jwks = fake_jwks("k1")
    worker_a = JWKSClient(clock=clock)
    worker_a.get_key("k1")
    jwks_server.up = False

    worker_b = JWKSClient(clock=clock)
    assert worker_b.get_key("k1") is not None
    assert jwks_server.hits == 1


def test_cold_start_with_nothing_anywhere_fails_closed(jwks_server, jwks_client):
    jwks_server.up = False
    with pytest.raises(JWKSUnavailable):
        jwks_client.get_key("k1")


def test_http_error_and_garbage_responses_are_treated_as_unavailable(jwks_server, jwks_client):
    jwks_server.status = 500
    jwks_server.jwks = {"error": "boom"}
    with pytest.raises(JWKSUnavailable):
        jwks_client.get_key("k1")


def test_non_rsa_or_non_signing_keys_are_ignored_not_fatal(jwks_server, jwks_client):
    good = fake_jwks("k1")["keys"][0]
    jwks_server.jwks = {"keys": [{"kty": "EC", "kid": "ec1"}, {**good, "kid": "enc", "use": "enc"}, good]}
    assert jwks_client.get_key("k1") is not None
    assert jwks_client.get_key("ec1") is None


def test_concurrent_cold_start_fetches_exactly_once(jwks_server, auth_config, clock):
    """20 requests hit a freshly started worker at the same instant. Single-flight
    locking means one HTTP fetch, not 20 (no thundering herd on the User Service)."""
    jwks_server.jwks = fake_jwks("k1")
    client = JWKSClient(clock=clock)
    set_jwks_client(client)
    barrier = threading.Barrier(20)
    found = []

    def worker():
        barrier.wait()
        found.append(client.get_key("k1") is not None)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert found == [True] * 20
    assert jwks_server.hits == 1
