"""Refresh rotation, reuse detection, the two-tab race, logout."""

import threading
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from tokens import refresh as refresh_module
from tokens.models import RefreshToken
from tokens.refresh import RefreshError, hash_token, issue_token_pair, rotate_refresh_token

URL = "/api/v1/auth/refresh"


def _post_refresh(raw):
    return APIClient().post(URL, {"refresh_token": raw}, format="json")


@pytest.mark.django_db
def test_rotation_issues_new_pair_and_consumes_old_token(customer):
    first = issue_token_pair(customer)
    resp = _post_refresh(first.refresh_token)
    assert resp.status_code == 200
    second = resp.json()
    assert second["refresh_token"] != first.refresh_token
    old = RefreshToken.objects.get(token_hash=hash_token(first.refresh_token))
    new = RefreshToken.objects.get(token_hash=hash_token(second["refresh_token"]))
    assert old.used_at is not None and old.replaced_by_id == new.id
    assert old.family_id == new.family_id
    assert len(RefreshToken.objects.filter(token_hash=first.refresh_token)) == 0  # raw never stored


@pytest.mark.django_db
def test_reuse_within_grace_window_replays_same_pair(customer):
    first = issue_token_pair(customer)
    a = _post_refresh(first.refresh_token).json()
    b = _post_refresh(first.refresh_token).json()
    assert a == b
    assert not RefreshToken.objects.filter(revoked_at__isnull=False).exists()


@pytest.mark.django_db
def test_reuse_after_grace_revokes_whole_family_and_revocation_is_persisted(customer):
    r1 = issue_token_pair(customer).refresh_token
    r2 = _post_refresh(r1).json()["refresh_token"]
    r3 = _post_refresh(r2).json()["refresh_token"]

    # The attacker replays R1 a minute later.
    RefreshToken.objects.filter(token_hash=hash_token(r1)).update(used_at=timezone.now() - timedelta(minutes=1))
    cache.clear()
    resp = _post_refresh(r1)
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "refresh_reused"

    # If the code raised INSIDE the atomic block, this UPDATE would have been
    # rolled back and R3 (the attacker's or the user's latest) would still work.
    family = RefreshToken.objects.get(token_hash=hash_token(r1)).family_id
    assert not RefreshToken.objects.filter(family_id=family, revoked_at__isnull=True).exists()
    assert _post_refresh(r3).json()["error"]["code"] == "refresh_revoked"


@pytest.mark.django_db
def test_other_families_survive_reuse_detection(customer):
    laptop = issue_token_pair(customer).refresh_token
    phone = issue_token_pair(customer).refresh_token
    _post_refresh(laptop)
    RefreshToken.objects.filter(token_hash=hash_token(laptop)).update(used_at=timezone.now() - timedelta(minutes=1))
    cache.clear()
    assert _post_refresh(laptop).status_code == 401
    assert _post_refresh(phone).status_code == 200


@pytest.mark.django_db(transaction=True)
def test_two_tabs_refreshing_simultaneously_get_identical_tokens_and_no_revocation(customer):
    """Real concurrency on a real PostgreSQL: both threads hit SELECT ... FOR UPDATE
    on the same row. One rotates; the other waits, then finds the replay entry."""
    raw = issue_token_pair(customer).refresh_token
    barrier = threading.Barrier(2)
    results = []

    def tab():
        try:
            barrier.wait()
            results.append(rotate_refresh_token(raw).refresh_token)
        except RefreshError as exc:
            results.append(exc.error_code)
        finally:
            connection.close()

    threads = [threading.Thread(target=tab) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 2 and results[0] == results[1], results
    assert RefreshToken.objects.count() == 2  # original + exactly ONE successor (no fork)
    assert not RefreshToken.objects.filter(revoked_at__isnull=False).exists()


@pytest.mark.django_db
def test_expired_refresh_token_rejected(customer):
    raw = issue_token_pair(customer).refresh_token
    RefreshToken.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    assert _post_refresh(raw).json()["error"]["code"] == "refresh_expired"


@pytest.mark.django_db
def test_garbage_refresh_token_rejected(customer):
    assert _post_refresh("not-a-real-token").json()["error"]["code"] == "refresh_invalid"


@pytest.mark.django_db
def test_rotation_still_works_when_redis_is_down(customer, monkeypatch):
    class BrokenCache:
        def set(self, *a, **k):
            raise ConnectionError("redis down")

        def get(self, *a, **k):
            raise ConnectionError("redis down")

    monkeypatch.setattr(refresh_module, "cache", BrokenCache())
    raw = issue_token_pair(customer).refresh_token
    assert _post_refresh(raw).status_code == 200  # grace window lost, rotation not


@pytest.mark.django_db
def test_logout_revokes_family_and_is_idempotent(customer):
    pair = issue_token_pair(customer)
    r2 = _post_refresh(pair.refresh_token).json()["refresh_token"]
    c = APIClient()
    assert c.post("/api/v1/auth/logout", {"refresh_token": r2}, format="json").status_code == 204
    assert c.post("/api/v1/auth/logout", {"refresh_token": r2}, format="json").status_code == 204
    assert _post_refresh(r2).json()["error"]["code"] == "refresh_revoked"


@pytest.mark.django_db
def test_logout_all_kills_every_family_and_current_access_token(customer, client_for):
    laptop = client_for(customer)
    phone = issue_token_pair(customer)
    assert laptop.post("/api/v1/auth/logout-all").status_code == 204
    assert laptop.get("/api/v1/users/me").json()["error"]["code"] == "token_revoked"
    assert _post_refresh(phone.refresh_token).status_code == 401
