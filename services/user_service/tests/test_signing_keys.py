"""Key bootstrap, encryption at rest, zero-downtime rotation."""

from datetime import timedelta

import jwt
import pytest
from django.core.management import call_command
from django.db import IntegrityError
from django.utils import timezone
from rest_framework.test import APIClient

from tokens import keys
from tokens.access import issue_access_token
from tokens.models import SigningKey


def _jwks_kids():
    return [k["kid"] for k in APIClient().get("/.well-known/jwks.json").json()["keys"]]


def _me_status(token):
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return c.get("/api/v1/users/me").status_code


@pytest.mark.django_db
def test_ensure_active_key_is_idempotent():
    a = keys.ensure_active_key()
    b = keys.ensure_active_key()
    assert a.kid == b.kid
    assert SigningKey.objects.count() == 1


@pytest.mark.django_db
def test_database_allows_only_one_active_key():
    keys.ensure_active_key()
    with pytest.raises(IntegrityError):
        keys._build_key(SigningKey.Status.ACTIVE).save(force_insert=True)


@pytest.mark.django_db
def test_private_key_is_encrypted_at_rest():
    key = keys.ensure_active_key()
    stored = bytes(SigningKey.objects.get(pk=key.kid).private_key_encrypted)
    assert b"PRIVATE KEY" not in stored
    assert stored.startswith(b"gAAAAA")  # Fernet token prefix


@pytest.mark.django_db
def test_activation_refused_until_verifiers_could_have_seen_the_key():
    keys.ensure_active_key()
    keys.generate_next_key()
    with pytest.raises(keys.KeyRotationError, match="may cache JWKS"):
        keys.activate_next_key()


@pytest.mark.django_db
def test_full_rotation_keeps_old_tokens_valid_until_prune(customer, settings):
    k1 = keys.ensure_active_key()
    old_token, _ = issue_access_token(customer)

    k2 = keys.generate_next_key()
    assert set(_jwks_kids()) == {k1.kid, k2.kid}          # published before use
    assert jwt.get_unverified_header(issue_access_token(customer)[0])["kid"] == k1.kid

    SigningKey.objects.filter(pk=k2.kid).update(created_at=timezone.now() - timedelta(hours=1))
    keys.activate_next_key()
    new_token, _ = issue_access_token(customer)
    assert jwt.get_unverified_header(new_token)["kid"] == k2.kid
    assert SigningKey.objects.get(pk=k1.kid).status == SigningKey.Status.RETIRED
    assert _me_status(old_token) == 200                     # retired key still verifies
    assert _me_status(new_token) == 200

    assert keys.prune_retired_keys() == []                  # too early: tokens may be alive
    SigningKey.objects.filter(pk=k1.kid).update(retired_at=timezone.now() - timedelta(hours=1))
    assert keys.prune_retired_keys() == [k1.kid]
    assert _jwks_kids() == [k2.kid]
    assert _me_status(old_token) == 401


@pytest.mark.django_db
def test_rotation_via_admin_api(admin, client_for):
    keys.ensure_active_key()
    c = client_for(admin)
    assert c.post("/api/v1/admin/signing-keys", {"action": "generate"}, format="json").status_code == 200
    conflict = c.post("/api/v1/admin/signing-keys", {"action": "activate"}, format="json")
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "key_rotation_conflict"
    forced = c.post("/api/v1/admin/signing-keys", {"action": "activate", "force": True}, format="json")
    assert [k["status"] for k in forced.json()["keys"]] == ["retired", "active"]


@pytest.mark.django_db
def test_management_commands(capsys):
    call_command("ensure_signing_key")
    call_command("rotate_signing_key", "generate")
    call_command("rotate_signing_key", "activate", "--force")
    out = capsys.readouterr().out
    assert "active signing key" in out and "ACTIVE key is now" in out
