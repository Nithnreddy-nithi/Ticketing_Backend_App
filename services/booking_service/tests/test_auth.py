"""Decentralised authentication inside this service (Phase 5)."""

import time
import uuid

import pytest
from rest_framework.test import APIClient

from ticketing_auth.revocation import record_revocation
from ticketing_auth.testing import make_token

URL = "/api/v1/auth/whoami"


def test_anonymous_request_gets_401_in_standard_error_shape():
    resp = APIClient().get(URL)
    assert resp.status_code == 401
    body = resp.json()
    assert body["error"]["code"] == "not_authenticated"
    assert body["request_id"]
    assert resp["WWW-Authenticate"].startswith("Bearer")


@pytest.mark.parametrize("role", ["customer", "organizer", "admin"])
def test_valid_token_identifies_caller_from_claims_alone(client_as, role):
    user_id = uuid.uuid4()
    resp = client_as(role, sub=user_id).get(URL)
    assert resp.status_code == 200
    assert resp.json()["id"] == str(user_id)
    assert resp.json()["role"] == role


def test_expired_token_returns_token_expired(client_as):
    resp = client_as(iat=int(time.time()) - 3600).get(URL)
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "token_expired"


def test_token_from_unknown_signing_key_is_rejected():
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {make_token(kid='not-published')}")
    assert c.get(URL).json()["error"]["code"] == "token_invalid"


def test_revoked_user_is_rejected_here_too(client_as):
    user_id = uuid.uuid4()
    iat = int(time.time()) - 60
    record_revocation(user_id, iat + 1)   # Phase 7: written by the user.tokens_revoked consumer
    resp = client_as(sub=user_id, iat=iat).get(URL)
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "token_revoked"


def test_health_endpoints_stay_public_outside_drf_auth():
    # Health stays public (plain Django views, outside DRF auth).
    assert APIClient().get("/health/live").status_code == 200
