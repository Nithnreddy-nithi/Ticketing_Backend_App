"""End-to-end through DRF: header -> verifier -> revocation -> TokenUser -> permissions."""

import base64
import hashlib
import hmac
import json
import time
import uuid
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from ticketing_auth.authentication import JWTAuthentication
from ticketing_auth.permissions import IsAdmin, IsCustomer, IsOrganizerOrAdmin, IsOwnerOrAdmin
from ticketing_auth.revocation import record_revocation
from ticketing_auth.testing import install_test_keys, make_token, fake_jwks

factory = APIRequestFactory()


class WhoAmI(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({"id": str(request.user.id), "role": request.user.role})


def call(view_cls, token=None, header=None):
    headers = {}
    if token:
        headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    if header is not None:
        headers["HTTP_AUTHORIZATION"] = header
    return view_cls.as_view()(factory.get("/", **headers))


def code(resp):
    return resp.data["detail"].code


def _b64(obj):
    raw = obj if isinstance(obj, bytes) else json.dumps(obj, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


@pytest.fixture
def keys(auth_config):
    return install_test_keys()


def test_valid_token_builds_principal_from_claims_without_any_lookup(keys):
    user_id = uuid.uuid4()
    resp = call(WhoAmI, make_token(sub=user_id, role="organizer"))
    assert resp.status_code == 200
    assert resp.data == {"id": str(user_id), "role": "organizer"}


def test_no_header_is_anonymous_and_permission_says_401(keys):
    resp = call(WhoAmI)
    assert resp.status_code == 401
    assert resp["WWW-Authenticate"].startswith("Bearer")


@pytest.mark.parametrize("header", ["Bearer", "Bearer a b", "Bearer not.a.jwt", "Bearer ünïcode"])
def test_malformed_headers(keys, header):
    assert call(WhoAmI, header=header).status_code == 401


def test_expired_token(keys):
    resp = call(WhoAmI, make_token(iat=int(time.time()) - 1000, ttl=300))
    assert resp.status_code == 401 and code(resp) == "token_expired"


@pytest.mark.parametrize("override", [{"aud": "other-system"}, {"iss": "evil-issuer"}])
def test_wrong_audience_or_issuer(keys, override):
    resp = call(WhoAmI, make_token(**override))
    assert resp.status_code == 401 and code(resp) == "token_invalid"


@pytest.mark.parametrize("claim", ["exp", "iat", "sub", "role", "jti"])
def test_missing_required_claim(keys, claim):
    assert call(WhoAmI, make_token(drop=(claim,))).status_code == 401


def test_unknown_role_and_non_uuid_subject_rejected_even_if_signed(keys):
    assert call(WhoAmI, make_token(role="superuser")).status_code == 401
    assert call(WhoAmI, make_token(sub="not-a-uuid")).status_code == 401


def test_token_signed_by_unknown_key_rejected(keys):
    # Signed by a key the User Service never published.
    assert call(WhoAmI, make_token(kid="attacker-key")).status_code == 401


def test_tampered_role_rejected(keys):
    header, payload, sig = make_token(role="customer").split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
    claims["role"] = "admin"
    assert call(WhoAmI, f"{header}.{_b64(claims)}.{sig}").status_code == 401


def test_alg_none_rejected(keys):
    now = int(time.time())
    claims = {"iss": "ticketing-user-service", "aud": "ticketing-api", "sub": str(uuid.uuid4()),
              "role": "admin", "jti": "x", "iat": now, "exp": now + 300}
    assert call(WhoAmI, f"{_b64({'alg': 'none', 'kid': 'test-key-1'})}.{_b64(claims)}.").status_code == 401


def test_hs256_confusion_with_public_key_rejected(keys):
    now = int(time.time())
    claims = {"iss": "ticketing-user-service", "aud": "ticketing-api", "sub": str(uuid.uuid4()),
              "role": "admin", "jti": "x", "iat": now, "exp": now + 300}
    public_jwk_json = json.dumps(fake_jwks()["keys"][0]).encode()
    signing_input = f"{_b64({'alg': 'HS256', 'kid': 'test-key-1'})}.{_b64(claims)}"
    sig = hmac.new(public_jwk_json, signing_input.encode(), hashlib.sha256).digest()
    assert call(WhoAmI, f"{signing_input}.{_b64(sig)}").status_code == 401


def test_foreign_alg_does_not_cost_a_jwks_refetch(jwks_server, auth_config):
    """alg is checked BEFORE key lookup, so junk tokens never reach the network."""
    jwks_server.jwks = fake_jwks()
    now = int(time.time())
    for _ in range(10):
        call(WhoAmI, f"{_b64({'alg': 'none', 'kid': f'r{_}'})}.{_b64({'iat': now})}.")
    assert jwks_server.hits == 0


def test_jwks_unavailable_is_503_not_401(jwks_server, auth_config):
    """If we can't get keys, the CLIENT's token may be perfectly fine. 401 would
    make clients drop it and log the user out; 503 says 'retry later'."""
    jwks_server.up = False
    resp = call(WhoAmI, make_token())
    assert resp.status_code == 503 and code(resp) == "auth_unavailable"


# ------------------------------------------------------------- revocation


def test_token_issued_before_cutoff_is_revoked(keys):
    user_id = uuid.uuid4()
    iat = int(time.time()) - 10
    record_revocation(user_id, iat + 5)
    resp = call(WhoAmI, make_token(sub=user_id, iat=iat))
    assert resp.status_code == 401 and code(resp) == "token_revoked"
    # A token issued at/after the cut-off (the user logged in again) works.
    assert call(WhoAmI, make_token(sub=user_id, iat=iat + 5)).status_code == 200


def test_revocation_keeps_latest_cutoff_when_events_arrive_out_of_order(keys):
    user_id = uuid.uuid4()
    assert record_revocation(user_id, 2000) == 2000
    assert record_revocation(user_id, 1000) == 2000   # late, older event ignored


def test_revocation_fails_open_when_cache_down(keys, monkeypatch):
    from ticketing_auth import revocation

    class Broken:
        def get(self, *a, **k):
            raise ConnectionError("redis down")

    monkeypatch.setattr(revocation, "_cache", lambda: Broken())
    assert call(WhoAmI, make_token()).status_code == 200


def test_other_users_are_not_affected_by_a_revocation(keys):
    record_revocation(uuid.uuid4(), int(time.time()) + 100)
    assert call(WhoAmI, make_token()).status_code == 200


# ------------------------------------------------------------- permissions


def _role_view(permission):
    class V(WhoAmI):
        permission_classes = [permission]

    return V


@pytest.mark.parametrize(
    "permission, allowed",
    [
        (IsCustomer, {"customer"}),
        (IsOrganizerOrAdmin, {"organizer", "admin"}),
        (IsAdmin, {"admin"}),
    ],
)
def test_role_permissions_follow_the_authorization_matrix(keys, permission, allowed):
    for role in ("customer", "organizer", "admin"):
        resp = call(_role_view(permission), make_token(role=role))
        assert (resp.status_code == 200) == (role in allowed), (permission.__name__, role)
        if role not in allowed:
            assert resp.status_code == 403


def test_owner_or_admin_object_permission(keys):
    owner, stranger = uuid.uuid4(), uuid.uuid4()
    event = SimpleNamespace(organizer_id=owner)
    perm = IsOwnerOrAdmin()
    view = SimpleNamespace(owner_field="organizer_id")

    def request_for(user_id, role):
        from ticketing_auth.principal import TokenUser

        return SimpleNamespace(user=TokenUser(id=user_id, role=role))

    assert perm.has_object_permission(request_for(owner, "organizer"), view, event)
    assert not perm.has_object_permission(request_for(stranger, "organizer"), view, event)
    assert perm.has_object_permission(request_for(stranger, "admin"), view, event)
    booking = SimpleNamespace(user_id=owner)
    assert perm.has_object_permission(request_for(owner, "customer"), SimpleNamespace(owner_field="user_id"), booking)


def test_shared_cache_is_cleared_between_tests():
    assert cache.get("auth:jwks") is None


# ------------------------------------------------------------- Phase 7
def test_tokens_revoked_event_handler_records_cutoff(keys):
    from ticketing_auth.events import handle_tokens_revoked

    user_id = uuid.uuid4()
    iat = int(time.time()) - 30
    handle_tokens_revoked({"payload": {"user_id": str(user_id), "revoked_before": iat + 10}})
    assert code(call(WhoAmI, make_token(sub=user_id, iat=iat))) == "token_revoked"


def test_record_revocation_is_atomic_max_on_real_redis(monkeypatch):
    """With Django's RedisCache, record_revocation runs a Lua script: one atomic
    'keep the larger value' step, and the value is readable via cache.get()."""
    redis = pytest.importorskip("redis")
    try:
        redis.Redis().ping()
    except Exception:  # noqa: BLE001
        pytest.skip("Redis not reachable")
    from django.core.cache.backends.redis import RedisCache

    from ticketing_auth import revocation

    cache = RedisCache("redis://localhost:6379/15", {"KEY_PREFIX": "authtest"})
    monkeypatch.setattr(revocation, "_cache", lambda: cache)
    user_id = uuid.uuid4()
    assert revocation.record_revocation(user_id, 2000) == 2000
    assert revocation.record_revocation(user_id, 1000) == 2000     # older event ignored
    assert revocation.record_revocation(user_id, 3000) == 3000
    assert revocation.revoked_before(user_id) == 3000              # Django reads what Lua wrote
    cache.clear()
