"""Phase 7: the User Service announces revocations through its outbox."""

import pytest
from rest_framework.test import APIClient
from ticketing_events.models import OutboxMessage

from .conftest import PASSWORD


def events(event_type=None):
    qs = OutboxMessage.objects.order_by("id")
    return list(qs.filter(event_type=event_type) if event_type else qs)


@pytest.mark.django_db
def test_password_change_publishes_tokens_revoked_with_the_exact_cutoff(customer, client_for):
    client_for(customer).post(
        "/api/v1/users/me/password", {"current_password": PASSWORD, "new_password": "Another-Strong-77"},
        format="json",
    )
    customer.refresh_from_db()
    [msg] = events("user.tokens_revoked")
    assert msg.exchange == "user.events"
    assert msg.envelope["payload"] == {
        "user_id": str(customer.pk),
        "revoked_before": int(customer.tokens_valid_after.timestamp()),   # same number the DB enforces
        "reason": "password_changed",
    }
    assert msg.aggregate_version == int(customer.tokens_valid_after.timestamp())
    assert msg.envelope["correlation_id"]   # the request ID travels with the event


@pytest.mark.django_db
def test_failed_password_change_publishes_nothing(customer, client_for):
    client_for(customer).post(
        "/api/v1/users/me/password", {"current_password": "wrong", "new_password": "Another-Strong-77"},
        format="json",
    )
    assert events() == []


@pytest.mark.django_db
def test_deactivation_publishes_revocation_and_deactivated(admin, customer, client_for):
    client_for(admin).patch(f"/api/v1/admin/users/{customer.pk}", {"is_active": False}, format="json")
    assert [m.event_type for m in events()] == ["user.tokens_revoked", "user.deactivated"]
    assert events("user.deactivated")[0].envelope["payload"] == {"user_id": str(customer.pk)}


@pytest.mark.django_db
def test_role_change_and_logout_all_publish_revocations(admin, customer, client_for):
    client_for(admin).patch(f"/api/v1/admin/users/{customer.pk}/role", {"role": "organizer"}, format="json")
    customer.refresh_from_db()
    # The role change revoked older tokens, so log in again: issue a token NOW (after the cut-off).
    assert client_for(customer, issued_seconds_ago=0).post("/api/v1/auth/logout-all").status_code == 204
    reasons = [m.envelope["payload"]["reason"] for m in events("user.tokens_revoked")]
    assert reasons == ["role_changed", "logout_all"]


@pytest.mark.django_db
def test_plain_logout_publishes_nothing(customer, client_for):
    """Logout only kills one refresh family; access tokens expire on their own (ADR-005)."""
    c = client_for(customer)
    APIClient().post("/api/v1/auth/logout", {"refresh_token": c.pair.refresh_token}, format="json")
    assert events() == []
