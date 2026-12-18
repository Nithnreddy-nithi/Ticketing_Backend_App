import time
from unittest.mock import patch

import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from accounts.models import Role, User
from tokens.refresh import issue_token_pair

PASSWORD = "Correct-Horse-42"


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()  # throttle counters and replay entries must not leak between tests
    yield
    cache.clear()


@pytest.fixture
def api():
    return APIClient()


@pytest.fixture
def make_user(db):
    def _make(email="alice@example.com", role=Role.CUSTOMER, password=PASSWORD, **extra):
        return User.objects.create_user(email=email, password=password, role=role, **extra)

    return _make


@pytest.fixture
def customer(make_user):
    return make_user("customer@example.com")


@pytest.fixture
def organizer(make_user):
    return make_user("organizer@example.com", role=Role.ORGANIZER)


@pytest.fixture
def admin(make_user):
    return make_user("admin@example.com", role=Role.ADMIN)


@pytest.fixture
def client_for():
    """APIClient authenticated with a real RS256 access token for `user`.

    The token is issued `issued_seconds_ago` in the past (default 5 s), like a
    real session. Without that, a token issued and revoked in the same second
    would survive the whole-second cut-off (see tokens/revocation.py).
    """

    def _client(user, issued_seconds_ago=5):
        with patch("tokens.access.time.time", return_value=time.time() - issued_seconds_ago):
            pair = issue_token_pair(user)
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {pair.access_token}")
        c.pair = pair
        return c

    return _client
