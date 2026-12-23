"""Phase 7: every Event Service state change is announced, atomically."""

import time
import uuid
from datetime import timedelta

import pytest
from rest_framework.test import APIClient
from ticketing_auth.testing import make_token
from ticketing_events.consumer import process
from ticketing_events.models import OutboxMessage
from ticketing_events.outbox import build_envelope

from events import services

from .conftest import future


def outbox(event_type=None):
    qs = OutboxMessage.objects.order_by("id")
    return list(qs.filter(event_type=event_type) if event_type else qs)


@pytest.mark.django_db
def test_publish_event_announces_once_even_if_called_twice(make_event):
    event = make_event(uuid.uuid4())
    services.publish_event(event_id=event.id)
    services.publish_event(event_id=event.id)          # idempotent retry: no second message
    [msg] = outbox("event.published")
    assert msg.exchange == "event.events"
    assert msg.aggregate_type == "event" and msg.aggregate_id == str(event.id)
    assert msg.aggregate_version == 2
    payload = msg.envelope["payload"]
    assert payload["title"] == "Coldplay Live" and payload["status"] == "published"
    assert payload["category"]["slug"] == "music"


@pytest.mark.django_db
def test_update_event_announces_new_version_and_stale_update_announces_nothing(make_event):
    event = make_event(uuid.uuid4())
    services.update_event(event_id=event.id, expected_version=1, changes={"title": "New"})
    with pytest.raises(services.VersionConflict):
        services.update_event(event_id=event.id, expected_version=1, changes={"title": "Stale"})
    [msg] = outbox("event.updated")
    assert msg.aggregate_version == 2 and msg.envelope["payload"]["title"] == "New"


@pytest.mark.django_db
def test_show_published_carries_everything_booking_and_search_need(make_event, make_venue, make_show):
    me = uuid.uuid4()
    show = make_show(make_event(me, published=True), make_venue(me))
    services.publish_show(show_id=show.id)
    [msg] = outbox("show.published")
    p = msg.envelope["payload"]
    assert p["show_id"] == str(show.id) and p["organizer_id"] == str(me)
    assert p["venue"]["city"] == "Bengaluru" and p["venue"]["capacity"] == 50
    assert p["prices"] == [
        {"category_code": "GOLD", "amount": "1499.00", "currency": "INR"},
        {"category_code": "PLATINUM", "amount": "4999.00", "currency": "INR"},
    ]
    assert [s["section"] for s in p["layout"]] == ["A", "B"]
    assert p["event"]["version"] == 2            # event was published (v2) before the show
    assert p["layout"][0]["rows"][0] == {"row": "1", "from": 1, "to": 10}
    assert msg.aggregate_version == 2


@pytest.mark.django_db
def test_failed_publish_leaves_no_message_atomicity(make_event, make_venue, make_show):
    """The overlap check fails AFTER we'd have liked to announce the show: the
    whole transaction rolls back, outbox row included. No ghost events."""
    me = uuid.uuid4()
    event, venue = make_event(me, published=True), make_venue(me)
    t = future(72)
    a = make_show(event, venue, starts=t)
    b = make_show(event, venue, starts=t + timedelta(hours=1))
    services.publish_show(show_id=a.id)
    with pytest.raises(services.VenueDoubleBooked):
        services.publish_show(show_id=b.id)
    assert [m.aggregate_id for m in outbox("show.published")] == [str(a.id)]


@pytest.mark.django_db
def test_cancel_event_announces_one_message_listing_every_cancelled_show(make_event, make_venue, make_show):
    me = uuid.uuid4()
    event, venue = make_event(me, published=True), make_venue(me)
    s1, s2 = make_show(event, venue), make_show(event, venue, starts=future(200))
    services.cancel_event(event_id=event.id)
    services.cancel_event(event_id=event.id)           # idempotent: nothing new
    [msg] = outbox("event.cancelled")
    assert sorted(msg.envelope["payload"]["show_ids"]) == sorted([str(s1.id), str(s2.id)])
    # each draft show went v1 → v2 in the cascade
    assert sorted((x["show_id"], x["version"]) for x in msg.envelope["payload"]["shows"]) == sorted(
        [(str(s1.id), 2), (str(s2.id), 2)])


@pytest.mark.django_db
def test_cancel_show_announces(make_event, make_venue, make_show):
    me = uuid.uuid4()
    show = make_show(make_event(me, published=True), make_venue(me))
    services.cancel_show(show_id=show.id)
    [msg] = outbox("show.cancelled")
    assert msg.envelope["payload"]["show_id"] == str(show.id)


@pytest.mark.django_db
def test_consuming_tokens_revoked_rejects_old_tokens_here(settings):
    """The Phase 5 gap, closed: once this service consumes user.tokens_revoked,
    a token issued before the cut-off is rejected here too."""
    user_id = uuid.uuid4()
    old_iat = int(time.time()) - 60
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {make_token(sub=user_id, role='organizer', iat=old_iat)}")
    assert client.get("/api/v1/auth/whoami").status_code == 200

    env = build_envelope(event_id=uuid.uuid4(), event_type="user.tokens_revoked", aggregate_type="user",
                         aggregate_id=user_id, aggregate_version=old_iat + 30,
                         payload={"user_id": str(user_id), "revoked_before": old_iat + 30, "reason": "role_changed"})
    handlers = {"user.tokens_revoked": "ticketing_auth.events.handle_tokens_revoked"}
    from ticketing_events.consumer import load_handlers

    assert process(env, queue="event-service.user-events", handlers=load_handlers(handlers)) == "handled"
    resp = client.get("/api/v1/auth/whoami")
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "token_revoked"
    # A redelivery of the same message is a harmless duplicate.
    assert process(env, queue="event-service.user-events", handlers=load_handlers(handlers)) == "duplicate"
