import pytest
from rest_framework.test import APIClient

from accounts.throttling import FailOpenScopedRateThrottle

LOGIN = "/api/v1/auth/login"


@pytest.fixture
def tight_limits(monkeypatch):
    monkeypatch.setattr(
        FailOpenScopedRateThrottle, "THROTTLE_RATES", {"login": "3/min", "register": "3/min", "refresh": "3/min"}
    )


@pytest.mark.django_db
def test_login_is_rate_limited_per_client(tight_limits, customer):
    c = APIClient()
    codes = [c.post(LOGIN, {"email": customer.email, "password": "wrong"}, format="json").status_code for _ in range(4)]
    assert codes == [401, 401, 401, 429]
    resp = c.post(LOGIN, {"email": customer.email, "password": "wrong"}, format="json")
    assert resp.json()["error"]["code"] == "throttled"
    assert "Retry-After" in resp


@pytest.mark.django_db
def test_throttle_fails_open_when_cache_is_down(tight_limits, customer, monkeypatch):
    class BrokenCache:
        def get(self, *a, **k):
            raise ConnectionError("redis down")

        set = get

    monkeypatch.setattr(FailOpenScopedRateThrottle, "cache", BrokenCache())
    c = APIClient()
    codes = {c.post(LOGIN, {"email": customer.email, "password": "wrong"}, format="json").status_code for _ in range(6)}
    assert codes == {401}  # never 500, never 429
