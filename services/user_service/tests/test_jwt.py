"""Access tokens and JWKS, including the attacks the verifier must refuse."""

import base64
import hashlib
import hmac
import json
import time

import jwt
import pytest
from django.conf import settings
from django.contrib.auth.hashers import make_password
from rest_framework.test import APIClient

from tokens.access import issue_access_token
from tokens.keys import ensure_active_key

from .conftest import PASSWORD


def _b64(data: dict | bytes) -> str:
    raw = data if isinstance(data, bytes) else json.dumps(data, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _bearer(token):
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return c


@pytest.mark.django_db
def test_login_returns_rs256_token_with_expected_claims(api, customer):
    resp = api.post("/api/v1/auth/login", {"email": "CUSTOMER@example.com", "password": PASSWORD}, format="json")
    assert resp.status_code == 200, resp.json()
    body = resp.json()
    assert body["token_type"] == "Bearer" and body["expires_in"] == settings.ACCESS_TOKEN_TTL_SECONDS
    header = jwt.get_unverified_header(body["access_token"])
    assert header["alg"] == "RS256" and header["kid"]
    claims = jwt.decode(body["access_token"], options={"verify_signature": False})
    assert claims["sub"] == str(customer.pk)
    assert claims["role"] == "customer"
    assert claims["iss"] == "ticketing-user-service" and claims["aud"] == "ticketing-api"
    assert claims["exp"] - claims["iat"] == settings.ACCESS_TOKEN_TTL_SECONDS
    assert "email" not in claims  # no PII in a token that is only base64-encoded


@pytest.mark.django_db
@pytest.mark.parametrize("email, password", [("customer@example.com", "wrong"), ("ghost@example.com", PASSWORD)])
def test_login_failures_are_indistinguishable(api, customer, email, password):
    resp = api.post("/api/v1/auth/login", {"email": email, "password": password}, format="json")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "invalid_credentials"


@pytest.mark.django_db
def test_legacy_pbkdf2_hash_is_upgraded_to_argon2_on_login(api, make_user):
    user = make_user("legacy@example.com")
    user.password = make_password(PASSWORD, hasher="pbkdf2_sha256")
    user.save()
    assert api.post("/api/v1/auth/login", {"email": user.email, "password": PASSWORD}, format="json").status_code == 200
    user.refresh_from_db()
    assert user.password.startswith("argon2$")


@pytest.mark.django_db
def test_another_service_can_verify_using_only_the_jwks(api, organizer):
    """Simulates Event/Booking: no DB, no private key, just the public JWKS."""
    token, _ = issue_access_token(organizer)
    resp = api.get("/.well-known/jwks.json")
    assert resp.status_code == 200
    assert "max-age" in resp["Cache-Control"]
    jwks = resp.json()
    assert all({"kty", "n", "e", "kid", "alg", "use"} <= set(k) for k in jwks["keys"])
    assert not any("d" in k for k in jwks["keys"])  # private exponent must never appear

    key_set = jwt.PyJWKSet.from_dict(jwks)
    kid = jwt.get_unverified_header(token)["kid"]
    public_key = next(k for k in key_set.keys if k.key_id == kid).key
    claims = jwt.decode(token, public_key, algorithms=["RS256"], audience="ticketing-api", issuer="ticketing-user-service")
    assert claims["role"] == "organizer"


@pytest.mark.django_db
def test_tampered_payload_is_rejected(customer):
    token, _ = issue_access_token(customer)
    header, payload, signature = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
    claims["role"] = "admin"  # privilege escalation attempt
    forged = f"{header}.{_b64(claims)}.{signature}"
    resp = _bearer(forged).get("/api/v1/users/me")
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "token_invalid"


@pytest.mark.django_db
def test_alg_none_token_is_rejected(customer):
    kid = ensure_active_key().kid
    now = int(time.time())
    claims = {"iss": "ticketing-user-service", "aud": "ticketing-api", "sub": str(customer.pk),
              "role": "admin", "jti": "x", "iat": now, "exp": now + 300}
    forged = f"{_b64({'alg': 'none', 'typ': 'JWT', 'kid': kid})}.{_b64(claims)}."
    assert _bearer(forged).get("/api/v1/users/me").status_code == 401


@pytest.mark.django_db
def test_rs256_to_hs256_confusion_attack_is_rejected(customer):
    """Attacker signs with HMAC using the PUBLIC key (which is public) as the
    secret. A verifier that trusts the token's `alg` header would accept it."""
    key = ensure_active_key()
    now = int(time.time())
    claims = {"iss": "ticketing-user-service", "aud": "ticketing-api", "sub": str(customer.pk),
              "role": "admin", "jti": "x", "iat": now, "exp": now + 300}
    signing_input = f"{_b64({'alg': 'HS256', 'typ': 'JWT', 'kid': key.kid})}.{_b64(claims)}"
    sig = hmac.new(key.public_key_pem.encode(), signing_input.encode(), hashlib.sha256).digest()
    forged = f"{signing_input}.{_b64(sig)}"
    assert _bearer(forged).get("/api/v1/users/me").status_code == 401


@pytest.mark.django_db
def test_expired_token_reports_token_expired(customer, settings):
    settings.ACCESS_TOKEN_TTL_SECONDS = -(settings.JWT_LEEWAY_SECONDS + 5)
    token, _ = issue_access_token(customer)
    resp = _bearer(token).get("/api/v1/users/me")
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "token_expired"


@pytest.mark.django_db
def test_token_for_another_audience_is_rejected(customer, settings):
    settings.JWT_AUDIENCE = "some-other-system"
    token, _ = issue_access_token(customer)
    settings.JWT_AUDIENCE = "ticketing-api"
    assert _bearer(token).get("/api/v1/users/me").status_code == 401


@pytest.mark.django_db
def test_unknown_kid_is_rejected(customer):
    token, _ = issue_access_token(customer)
    header, payload, sig = token.split(".")
    h = json.loads(base64.urlsafe_b64decode(header + "=="))
    h["kid"] = "does-not-exist"
    assert _bearer(f"{_b64(h)}.{payload}.{sig}").get("/api/v1/users/me").status_code == 401


@pytest.mark.django_db
@pytest.mark.parametrize("header", ["Bearer", "Bearer a b", "Bearer not-a-jwt"])
def test_malformed_authorization_headers(header):
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=header)
    assert c.get("/api/v1/users/me").status_code == 401
