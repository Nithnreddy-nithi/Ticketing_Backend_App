import threading

import pytest
from django.db import IntegrityError, connection

from accounts.models import Role, User
from accounts.services import EmailAlreadyRegistered, register_user

from .conftest import PASSWORD

URL = "/api/v1/auth/register"


@pytest.mark.django_db
def test_register_creates_customer_with_argon2_hash(api):
    resp = api.post(URL, {"email": "  Bob@Example.COM ", "password": PASSWORD, "full_name": "Bob"}, format="json")
    assert resp.status_code == 201, resp.json()
    body = resp.json()
    assert body["email"] == "bob@example.com"
    assert body["role"] == "customer"
    assert "password" not in body
    user = User.objects.get(email="bob@example.com")
    assert user.password.startswith("argon2$argon2id$")
    assert user.check_password(PASSWORD)


@pytest.mark.django_db
def test_client_cannot_self_assign_role(api):
    resp = api.post(URL, {"email": "eve@example.com", "password": PASSWORD, "role": "admin"}, format="json")
    assert resp.status_code == 201
    assert User.objects.get(email="eve@example.com").role == Role.CUSTOMER


@pytest.mark.django_db
def test_duplicate_email_is_case_insensitive_and_returns_409(api, make_user):
    make_user("carol@example.com")
    resp = api.post(URL, {"email": "CAROL@example.com", "password": PASSWORD}, format="json")
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "email_taken"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "password, fragment",
    [("short1!", "too short"), ("1234567890123", "entirely numeric"), ("password1234", "too common")],
)
def test_weak_passwords_rejected_with_standard_error_shape(api, password, fragment):
    resp = api.post(URL, {"email": "dave@example.com", "password": password}, format="json")
    assert resp.status_code == 400
    err = resp.json()["error"]
    assert err["code"] == "validation_error"
    assert any(fragment in msg for msg in err["details"]["password"])
    assert resp.json()["request_id"]


@pytest.mark.django_db
def test_oversized_password_rejected_before_hashing(api):
    resp = api.post(URL, {"email": "dos@example.com", "password": "x" * 10_000}, format="json")
    assert resp.status_code == 400


@pytest.mark.django_db
def test_database_rejects_non_normalised_email_even_if_code_is_bypassed():
    with pytest.raises(IntegrityError):
        User.objects.bulk_create([User(email="Mixed@Example.com")])  # bypasses the manager


@pytest.mark.django_db(transaction=True)
def test_concurrent_registration_of_same_email_creates_exactly_one_user():
    """Five requests race. A pre-check (exists()) would let several through; the
    UNIQUE constraint lets exactly one INSERT win."""
    n = 5
    barrier = threading.Barrier(n)
    outcomes = []

    def worker(i):
        try:
            barrier.wait()
            register_user(email="Race@Example.com" if i % 2 else "race@example.com", password=PASSWORD)
            outcomes.append("created")
        except EmailAlreadyRegistered:
            outcomes.append("taken")
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(outcomes) == ["created"] + ["taken"] * (n - 1)
    assert User.objects.filter(email="race@example.com").count() == 1
