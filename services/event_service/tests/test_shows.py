import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from events.models import Show, Status

from .conftest import PRICES, future


def _show_body(venue, starts=None, hours=3, prices=None):
    starts = starts or future(48)
    return {
        "venue_id": str(venue.id),
        "starts_at": starts.isoformat(),
        "ends_at": (starts + timedelta(hours=hours)).isoformat(),
        "prices": [{"category_code": c, "amount": str(a)} for c, a in (prices or PRICES).items()],
    }


def _err(resp):
    return resp.json()["error"]["code"]


@pytest.fixture
def setup(make_event, make_venue, client_as):
    me = uuid.uuid4()
    return {
        "me": me,
        "client": client_as("organizer", sub=me),
        "event": make_event(me, published=True),
        "venue": make_venue(me),
    }


# ------------------------------------------------------------------ create
@pytest.mark.django_db
def test_create_show_with_prices(setup):
    s = setup
    resp = s["client"].post(f"/api/v1/events/{s['event'].id}/shows", _show_body(s["venue"]), format="json")
    assert resp.status_code == 201, resp.json()
    body = resp.json()
    assert body["status"] == "draft"
    assert {p["category_code"]: p["amount"] for p in body["prices"]} == {"PLATINUM": "4999.00", "GOLD": "1499.00"}


@pytest.mark.django_db
def test_cannot_schedule_into_another_organizers_venue(setup, make_venue):
    s = setup
    foreign = make_venue(uuid.uuid4(), name="Not yours")
    resp = s["client"].post(f"/api/v1/events/{s['event'].id}/shows", _show_body(foreign), format="json")
    assert resp.status_code == 422 and _err(resp) == "venue_not_owned"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kwargs, status, code",
    [
        ({"starts": timezone.now() - timedelta(hours=1)}, 422, "show_in_past"),
        ({"prices": {"DIAMOND": "100.00"}}, 422, "unknown_price_category"),
        ({"hours": 0}, 400, "validation_error"),
    ],
)
def test_create_show_business_rules(setup, kwargs, status, code):
    s = setup
    resp = s["client"].post(f"/api/v1/events/{s['event'].id}/shows", _show_body(s["venue"], **kwargs), format="json")
    assert resp.status_code == status and _err(resp) == code


@pytest.mark.django_db
def test_negative_or_zero_price_rejected(setup):
    s = setup
    resp = s["client"].post(
        f"/api/v1/events/{s['event'].id}/shows", _show_body(s["venue"], prices={"GOLD": "0.00"}), format="json"
    )
    assert resp.status_code == 400


# ------------------------------------------------------------------ publish rules
@pytest.mark.django_db
def test_show_of_draft_event_cannot_be_published(make_event, make_venue, make_show, client_as):
    me = uuid.uuid4()
    show = make_show(make_event(me), make_venue(me))
    resp = client_as("organizer", sub=me).post(f"/api/v1/shows/{show.id}/publish")
    assert resp.status_code == 422 and _err(resp) == "event_not_published"


@pytest.mark.django_db
def test_every_seat_category_must_be_priced_before_publish(setup, make_show):
    s = setup
    show = make_show(s["event"], s["venue"], prices={"GOLD": PRICES["GOLD"]})
    resp = s["client"].post(f"/api/v1/shows/{show.id}/publish")
    assert resp.status_code == 422 and _err(resp) == "prices_incomplete"
    assert resp.json()["error"]["details"]["missing"] == ["PLATINUM"]


@pytest.mark.django_db
def test_publish_show_success_and_idempotent(setup, make_show):
    s = setup
    show = make_show(s["event"], s["venue"])
    first = s["client"].post(f"/api/v1/shows/{show.id}/publish").json()
    again = s["client"].post(f"/api/v1/shows/{show.id}/publish").json()
    assert first["status"] == again["status"] == "published"
    assert first["version"] == again["version"] == 2


# ------------------------------------------------------------------ exclusion constraint
@pytest.mark.django_db
def test_overlapping_published_shows_at_same_venue_are_impossible(setup, make_show):
    s = setup
    t = future(72)
    a = make_show(s["event"], s["venue"], starts=t, hours=3)                       # 72h → 75h
    b = make_show(s["event"], s["venue"], starts=t + timedelta(hours=2), hours=3)  # 74h → 77h: overlaps
    assert s["client"].post(f"/api/v1/shows/{a.id}/publish").status_code == 200
    resp = s["client"].post(f"/api/v1/shows/{b.id}/publish")
    assert resp.status_code == 409 and _err(resp) == "venue_double_booked"
    assert Show.objects.get(pk=b.id).status == Status.DRAFT     # failed publish left it untouched


@pytest.mark.django_db
def test_back_to_back_shows_do_not_overlap_half_open_range(setup, make_show):
    s = setup
    t = future(72)
    a = make_show(s["event"], s["venue"], starts=t, hours=3)
    b = make_show(s["event"], s["venue"], starts=t + timedelta(hours=3), hours=3)  # starts exactly at a's end
    assert s["client"].post(f"/api/v1/shows/{a.id}/publish").status_code == 200
    assert s["client"].post(f"/api/v1/shows/{b.id}/publish").status_code == 200


@pytest.mark.django_db
def test_overlap_allowed_for_drafts_and_cancelled_shows(setup, make_show):
    s = setup
    t = future(72)
    a = make_show(s["event"], s["venue"], starts=t)
    b = make_show(s["event"], s["venue"], starts=t)          # two overlapping drafts: fine
    s["client"].post(f"/api/v1/shows/{a.id}/publish")
    s["client"].post(f"/api/v1/shows/{a.id}/cancel")         # cancelled shows free the slot
    assert s["client"].post(f"/api/v1/shows/{b.id}/publish").status_code == 200


# ------------------------------------------------------------------ edits
@pytest.mark.django_db
def test_published_show_is_immutable(setup, make_show):
    s = setup
    show = make_show(s["event"], s["venue"])
    s["client"].post(f"/api/v1/shows/{show.id}/publish")
    resp = s["client"].patch(f"/api/v1/shows/{show.id}", {"version": 2, "high_demand": True}, format="json")
    assert resp.status_code == 409 and _err(resp) == "invalid_state_transition"


@pytest.mark.django_db
def test_draft_show_edit_replaces_prices_and_checks_version(setup, make_show):
    s = setup
    show = make_show(s["event"], s["venue"])
    ok = s["client"].patch(
        f"/api/v1/shows/{show.id}",
        {"version": 1, "high_demand": True, "prices": [{"category_code": "GOLD", "amount": "999.00"}]},
        format="json",
    )
    assert ok.status_code == 200
    assert ok.json()["high_demand"] is True and ok.json()["version"] == 2
    assert [p["category_code"] for p in ok.json()["prices"]] == ["GOLD"]
    stale = s["client"].patch(f"/api/v1/shows/{show.id}", {"version": 1, "high_demand": False}, format="json")
    assert stale.status_code == 409 and _err(stale) == "version_conflict"


# ------------------------------------------------------------------ visibility
@pytest.mark.django_db
def test_draft_shows_hidden_from_public_published_visible(setup, make_show):
    s = setup
    draft = make_show(s["event"], s["venue"])
    published = make_show(s["event"], s["venue"], starts=future(200))
    s["client"].post(f"/api/v1/shows/{published.id}/publish")
    anon = APIClient()
    assert anon.get(f"/api/v1/shows/{draft.id}").status_code == 404
    assert anon.get(f"/api/v1/shows/{published.id}").status_code == 200
    listed = anon.get(f"/api/v1/events/{s['event'].id}/shows").json()
    assert [x["id"] for x in listed] == [str(published.id)]
    assert len(s["client"].get(f"/api/v1/events/{s['event'].id}/shows").json()) == 2   # owner sees both


@pytest.mark.django_db
def test_another_organizer_cannot_cancel_my_show(setup, make_show, client_as):
    s = setup
    show = make_show(s["event"], s["venue"])
    s["client"].post(f"/api/v1/shows/{show.id}/publish")
    assert client_as("organizer").post(f"/api/v1/shows/{show.id}/cancel").status_code == 403
    assert client_as("admin").post(f"/api/v1/shows/{show.id}/cancel").status_code == 200
