import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from ticketing_auth.jwks import set_jwks_client
from ticketing_auth.testing import install_test_keys, make_token


@pytest.fixture(autouse=True)
def test_keys():
    """Every test runs with throwaway RSA keys preloaded: no User Service, no network."""
    cache.clear()
    client = install_test_keys()
    yield client
    set_jwks_client(None)
    cache.clear()


@pytest.fixture
def client_as():
    def _client(role="customer", **claims):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {make_token(role=role, **claims)}")
        return c

    return _client
