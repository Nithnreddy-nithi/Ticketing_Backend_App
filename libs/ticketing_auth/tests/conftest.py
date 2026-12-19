"""Library tests run without any service: a minimal Django config, a fake clock,
and a REAL local HTTP server playing the User Service's JWKS endpoint."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import django
import pytest
from django.conf import settings


def pytest_configure():
    settings.configure(
        SECRET_KEY="lib-tests",
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth", "rest_framework"],
        DATABASES={},
        CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
        REST_FRAMEWORK={"UNAUTHENTICATED_USER": None},
        TICKETING_AUTH={"JWKS_URL": "http://127.0.0.1:1/unset"},
        USE_TZ=True,
    )
    django.setup()


class FakeClock:
    def __init__(self, start=1_000_000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class JWKSServerState:
    def __init__(self):
        self.jwks = {"keys": []}
        self.status = 200
        self.cache_control = None
        self.hits = 0
        self.up = True


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def jwks_server():
    state = JWKSServerState()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            state.hits += 1
            if not state.up:
                # Simulate a dead service: drop the connection without answering.
                self.close_connection = True
                self.wfile.flush()
                self.connection.shutdown(2)
                return
            body = json.dumps(state.jwks).encode()
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            if state.cache_control:
                self.send_header("Cache-Control", state.cache_control)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # keep test output quiet
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_port}/.well-known/jwks.json"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def auth_config(jwks_server):
    """Point the library at the fake server; restore afterwards."""
    from django.core.cache import cache

    from ticketing_auth.jwks import set_jwks_client

    old = settings.TICKETING_AUTH
    settings.TICKETING_AUTH = {"JWKS_URL": jwks_server.url, "JWKS_HTTP_TIMEOUT_SECONDS": 1.0}
    cache.clear()
    yield settings.TICKETING_AUTH
    settings.TICKETING_AUTH = old
    set_jwks_client(None)
    cache.clear()


@pytest.fixture
def jwks_client(auth_config, clock):
    from ticketing_auth.jwks import JWKSClient, set_jwks_client

    client = JWKSClient(clock=clock)
    set_jwks_client(client)
    return client
