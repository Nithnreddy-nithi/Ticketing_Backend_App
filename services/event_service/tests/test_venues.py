import uuid

import pytest
from django.db import IntegrityError
from rest_framework.test import APIClient

from events.models import Venue, VenueRow

from .conftest import LAYOUT

URL = "/api/v1/venues"
BODY = {"name": "Arena", "city": "Bengaluru", "latitude": "12.971599", "longitude": "77.594566", "sections": LAYOUT}


@pytest.mark.django_db
def test_organizer_creates_venue_with_layout_and_capacity_is_computed(client_as):
    me = uuid.uuid4()
    resp = client_as("organizer", sub=me).post(URL, {**BODY, "organizer_id": str(uuid.uuid4())}, format="json")
    assert resp.status_code == 201, resp.json()
    body = resp.json()
    assert body["capacity"] == 50                      # 10 + 10 + 30
    assert body["organizer_id"] == str(me)             # from the token, never from the body
    assert [s["section"] for s in body["layout"]] == ["A", "B"]
    assert body["layout"][0]["rows"][0] == {"row": "1", "from": 1, "to": 10}


@pytest.mark.django_db
@pytest.mark.parametrize("role, expected", [("customer", 403), (None, 401)])
def test_only_organizers_and_admins_create_venues(client_as, role, expected):
    client = client_as(role) if role else APIClient()
    assert client.post(URL, BODY, format="json").status_code == expected


@pytest.mark.django_db
@pytest.mark.parametrize(
    "sections, fragment",
    [
        ([LAYOUT[0], {**LAYOUT[1], "code": "A"}], "unique"),
        ([{**LAYOUT[0], "rows": [{"label": "1", "seat_from": 10, "seat_to": 5}]}], "seat_to"),
        ([{**LAYOUT[0], "rows": [{"label": "1", "seat_from": 1, "seat_to": 5}] * 2}], "unique"),
        ([{**LAYOUT[0], "category_code": "gold lowercase"}], "category_code"),
    ],
)
def test_layout_validation(client_as, sections, fragment):
    resp = client_as("organizer").post(URL, {**BODY, "sections": sections}, format="json")
    assert resp.status_code == 400
    assert fragment in str(resp.json()["error"]["details"])


@pytest.mark.django_db
def test_capacity_limit_is_a_business_rule_422(client_as):
    huge = [{"code": f"S{i}", "category_code": "GOLD",
             "rows": [{"label": str(r), "seat_from": 1, "seat_to": 10_000} for r in range(5)]} for i in range(3)]
    resp = client_as("organizer").post(URL, {**BODY, "sections": huge}, format="json")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "capacity_too_large"


@pytest.mark.django_db
def test_venue_creation_is_atomic(client_as, monkeypatch):
    """If anything fails mid-way, no half-built venue remains (transaction rollback)."""
    from events import services

    original = VenueRow.objects.bulk_create
    calls = {"n": 0}

    def fail_on_second_section(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk full")
        return original(*args, **kwargs)

    monkeypatch.setattr(VenueRow.objects, "bulk_create", fail_on_second_section)
    with pytest.raises(RuntimeError):
        services.create_venue(organizer_id=uuid.uuid4(), name="X", city="Y", sections=LAYOUT)
    assert Venue.objects.count() == 0


@pytest.mark.django_db
def test_organizers_list_only_their_venues_admins_list_all(client_as, make_venue):
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    make_venue(mine, "Mine")
    make_venue(theirs, "Theirs")
    assert [v["name"] for v in client_as("organizer", sub=mine).get(URL).json()["results"]] == ["Mine"]
    assert client_as("admin").get(URL).json()["count"] == 2


@pytest.mark.django_db
def test_venue_detail_is_public(make_venue):
    venue = make_venue(uuid.uuid4())
    resp = APIClient().get(f"{URL}/{venue.id}")
    assert resp.status_code == 200 and resp.json()["capacity"] == 50


@pytest.mark.django_db
def test_database_rejects_inverted_seat_range_even_without_the_api(make_venue):
    venue = make_venue(uuid.uuid4())
    section = venue.sections.first()
    with pytest.raises(IntegrityError):
        VenueRow.objects.create(section=section, label="Z", seat_from=10, seat_to=1)
