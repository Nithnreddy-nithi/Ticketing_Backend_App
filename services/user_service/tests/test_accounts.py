import pytest
from rest_framework.test import APIClient

from accounts.models import Role, User
from tokens.models import RefreshToken

from .conftest import PASSWORD


@pytest.mark.django_db
def test_me_requires_authentication(api):
    resp = api.get("/api/v1/users/me")
    assert resp.status_code == 401
    assert resp["WWW-Authenticate"].startswith("Bearer")
    assert resp.json()["error"]["code"] == "not_authenticated"


@pytest.mark.django_db
def test_me_get_and_patch_only_changes_allowed_fields(customer, client_for):
    c = client_for(customer)
    assert c.get("/api/v1/users/me").json()["email"] == "customer@example.com"
    resp = c.patch(
        "/api/v1/users/me", {"full_name": "New Name", "role": "admin", "email": "x@y.com"}, format="json"
    )
    assert resp.status_code == 200
    customer.refresh_from_db()
    assert customer.full_name == "New Name"
    assert customer.role == Role.CUSTOMER
    assert customer.email == "customer@example.com"


@pytest.mark.django_db
def test_password_change_revokes_every_session_but_new_login_works_immediately(customer, client_for):
    c = client_for(customer)
    old_refresh = c.pair.refresh_token
    resp = c.post(
        "/api/v1/users/me/password",
        {"current_password": PASSWORD, "new_password": "Another-Strong-77"},
        format="json",
    )
    assert resp.status_code == 204

    # old access token: cut off (iat < tokens_valid_after)
    assert c.get("/api/v1/users/me").json()["error"]["code"] == "token_revoked"
    # old refresh token: revoked
    r = APIClient().post("/api/v1/auth/refresh", {"refresh_token": old_refresh}, format="json")
    assert r.json()["error"]["code"] == "refresh_revoked"
    assert not RefreshToken.objects.filter(user=customer, revoked_at__isnull=True).exists()

    # Same-second login must NOT be caught by the cut-off (whole-second flooring).
    login = APIClient().post(
        "/api/v1/auth/login", {"email": customer.email, "password": "Another-Strong-77"}, format="json"
    )
    assert login.status_code == 200
    fresh = APIClient()
    fresh.credentials(HTTP_AUTHORIZATION=f"Bearer {login.json()['access_token']}")
    assert fresh.get("/api/v1/users/me").status_code == 200


@pytest.mark.django_db
def test_password_change_with_wrong_current_password(customer, client_for):
    resp = client_for(customer).post(
        "/api/v1/users/me/password", {"current_password": "nope", "new_password": "Another-Strong-77"}, format="json"
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_current_password"


@pytest.mark.django_db
def test_password_change_with_weak_new_password_is_400_not_500(customer, client_for):
    resp = client_for(customer).post(
        "/api/v1/users/me/password", {"current_password": PASSWORD, "new_password": "123"}, format="json"
    )
    assert resp.status_code == 400
    assert "new_password" in resp.json()["error"]["details"]


# ------------------------------------------------------------------ admin


@pytest.mark.django_db
@pytest.mark.parametrize("role_fixture", ["customer", "organizer"])
def test_non_admins_cannot_use_admin_endpoints(request, role_fixture, client_for):
    user = request.getfixturevalue(role_fixture)
    resp = client_for(user).get("/api/v1/admin/users")
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "permission_denied"


@pytest.mark.django_db
def test_admin_lists_and_filters_users(admin, customer, organizer, client_for):
    c = client_for(admin)
    body = c.get("/api/v1/admin/users").json()
    assert body["count"] == 3
    only_orgs = c.get("/api/v1/admin/users?role=organizer").json()["results"]
    assert [u["email"] for u in only_orgs] == ["organizer@example.com"]


@pytest.mark.django_db
def test_promotion_to_organizer_revokes_tokens_so_new_role_is_picked_up(admin, customer, client_for):
    customer_client = client_for(customer)
    resp = client_for(admin).patch(f"/api/v1/admin/users/{customer.pk}/role", {"role": "organizer"}, format="json")
    assert resp.status_code == 200
    assert resp.json()["role"] == "organizer"
    assert customer_client.get("/api/v1/users/me").json()["error"]["code"] == "token_revoked"


@pytest.mark.django_db
def test_admin_cannot_demote_or_deactivate_self(admin, client_for):
    c = client_for(admin)
    r1 = c.patch(f"/api/v1/admin/users/{admin.pk}/role", {"role": "customer"}, format="json")
    r2 = c.patch(f"/api/v1/admin/users/{admin.pk}", {"is_active": False}, format="json")
    assert r1.status_code == r2.status_code == 409
    assert r1.json()["error"]["code"] == "cannot_modify_self"


@pytest.mark.django_db
def test_deactivation_blocks_tokens_login_and_refresh(admin, customer, client_for):
    victim = client_for(customer)
    resp = client_for(admin).patch(f"/api/v1/admin/users/{customer.pk}", {"is_active": False}, format="json")
    assert resp.status_code == 200 and resp.json()["is_active"] is False

    assert victim.get("/api/v1/users/me").status_code == 401
    login = APIClient().post("/api/v1/auth/login", {"email": customer.email, "password": PASSWORD}, format="json")
    assert login.json()["error"]["code"] == "invalid_credentials"
    refresh = APIClient().post("/api/v1/auth/refresh", {"refresh_token": victim.pair.refresh_token}, format="json")
    assert refresh.status_code == 401


@pytest.mark.django_db
def test_unknown_user_id_is_404(admin, client_for):
    resp = client_for(admin).get("/api/v1/admin/users/00000000-0000-0000-0000-000000000000")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"


@pytest.mark.django_db
def test_createsuperuser_path_creates_admin():
    user = User.objects.create_superuser(email="Root@Example.com", password=PASSWORD)
    assert user.role == Role.ADMIN and user.email == "root@example.com"


@pytest.mark.django_db
def test_documented_one_second_window_token_issued_in_same_second_survives(customer, client_for):
    """Pins down the trade-off in tokens/revocation.py. If this test ever fails,
    the cut-off semantics changed: update the docs and the other services."""
    import jwt

    from tokens.revocation import revoke_all_sessions

    c = client_for(customer, issued_seconds_ago=0)
    cutoff = int(revoke_all_sessions(customer, reason="test").timestamp())
    # Compare the token's REAL iat (an earlier version sampled the clock a
    # third time here and failed ~1 run in 10 when a second boundary fell
    # between issuing and revoking).
    iat = jwt.decode(c.pair.access_token, options={"verify_signature": False})["iat"]
    expected = 200 if iat == cutoff else 401   # same second survives; earlier second is revoked
    assert c.get("/api/v1/users/me").status_code == expected
