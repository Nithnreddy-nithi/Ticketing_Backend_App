import uuid

import pytest
from rest_framework.test import APIClient

from events.models import Show, Status

URL = "/api/v1/events"


def _create(client, category, **extra):
    return client.post(URL, {"category_id": str(category.id), "title": "Coldplay Live", **extra}, format="json")


# ------------------------------------------------------------------ categories
@pytest.mark.django_db
def test_categories_public_read_admin_write(client_as):
    assert APIClient().get("/api/v1/categories").status_code == 200
    assert client_as("organizer").post("/api/v1/categories", {"slug": "comedy", "name": "Comedy"}).status_code == 403
    admin = client_as("admin")
    assert admin.post("/api/v1/categories", {"slug": "comedy", "name": "Comedy"}).status_code == 201
    dup = admin.post("/api/v1/categories", {"slug": "comedy", "name": "Again"})
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "category_exists"


# ------------------------------------------------------------------ create + visibility
@pytest.mark.django_db
def test_create_event_is_draft_owned_by_caller(client_as, category):
    me = uuid.uuid4()
    resp = _create(client_as("organizer", sub=me), category, organizer_id=str(uuid.uuid4()), status="published")
    assert resp.status_code == 201
    body = resp.json()
    assert body["organizer_id"] == str(me)   # body value ignored
    assert body["status"] == "draft"         # status can't be set on create
    assert body["version"] == 1


@pytest.mark.django_db
def test_customers_cannot_create_events(client_as, category):
    assert _create(client_as("customer"), category).status_code == 403


@pytest.mark.django_db
def test_drafts_are_invisible_to_others_404_not_403(client_as, make_event):
    owner = uuid.uuid4()
    event = make_event(owner)
    url = f"{URL}/{event.id}"
    assert client_as("organizer", sub=owner).get(url).status_code == 200
    assert client_as("admin").get(url).status_code == 200
    assert client_as("organizer").get(url).status_code == 404     # another organizer
    assert APIClient().get(url).status_code == 404                 # anonymous
    # Writes too: a non-owner can't even learn that the draft exists.
    assert client_as("organizer").post(f"{url}/publish").status_code == 404


@pytest.mark.django_db
def test_published_event_is_public_but_only_owner_can_modify(client_as, make_event):
    event = make_event(uuid.uuid4(), published=True)
    url = f"{URL}/{event.id}"
    assert APIClient().get(url).status_code == 200
    resp = client_as("organizer").patch(url, {"version": event.version, "title": "Hacked"}, format="json")
    assert resp.status_code == 403            # visible, so 403 (not 404) is honest here


@pytest.mark.django_db
def test_list_shows_own_events_only(client_as, make_event):
    me = uuid.uuid4()
    make_event(me, title="Mine")
    make_event(uuid.uuid4(), title="Theirs")
    titles = [e["title"] for e in client_as("organizer", sub=me).get(URL).json()["results"]]
    assert titles == ["Mine"]


# ------------------------------------------------------------------ state machine
@pytest.mark.django_db
def test_publish_is_idempotent_and_bumps_version_once(client_as, make_event):
    me = uuid.uuid4()
    event = make_event(me)
    c = client_as("organizer", sub=me)
    first = c.post(f"{URL}/{event.id}/publish").json()
    second = c.post(f"{URL}/{event.id}/publish").json()
    assert first["status"] == second["status"] == "published"
    assert first["version"] == second["version"] == 2
    assert first["published_at"]


@pytest.mark.django_db
def test_cancel_cascades_to_all_shows_atomically(client_as, make_event, make_venue, make_show):
    me = uuid.uuid4()
    event, venue = make_event(me, published=True), make_venue(me)
    s1, s2 = make_show(event, venue), make_show(event, venue, hours=1)
    from events.services import publish_show

    publish_show(show_id=s1.id)
    resp = client_as("organizer", sub=me).post(f"{URL}/{event.id}/cancel")
    assert resp.json()["status"] == "cancelled"
    assert set(Show.objects.filter(id__in=[s1.id, s2.id]).values_list("status", flat=True)) == {Status.CANCELLED}


@pytest.mark.django_db
def test_cancelled_event_is_terminal(client_as, make_event):
    me = uuid.uuid4()
    event = make_event(me)
    c = client_as("organizer", sub=me)
    c.post(f"{URL}/{event.id}/cancel")
    pub = c.post(f"{URL}/{event.id}/publish")
    assert pub.status_code == 409 and pub.json()["error"]["code"] == "invalid_state_transition"
    edit = c.patch(f"{URL}/{event.id}", {"version": 2, "title": "x"}, format="json")
    assert edit.status_code == 409
    # Cancelling again is a harmless no-op (idempotent).
    assert c.post(f"{URL}/{event.id}/cancel").status_code == 200


# ------------------------------------------------------------------ optimistic locking
@pytest.mark.django_db
def test_patch_with_current_version_succeeds_and_increments(client_as, make_event):
    me = uuid.uuid4()
    event = make_event(me)
    resp = client_as("organizer", sub=me).patch(f"{URL}/{event.id}", {"version": 1, "title": "New"}, format="json")
    assert resp.status_code == 200
    assert resp.json()["title"] == "New" and resp.json()["version"] == 2


@pytest.mark.django_db
def test_patch_with_stale_version_is_rejected_not_overwritten(client_as, make_event):
    """Alice and Bob both open version 1. Alice saves (-> v2). Bob saves with v1:
    without a version check Bob would silently erase Alice's edit (lost update)."""
    me = uuid.uuid4()
    event = make_event(me)
    c = client_as("organizer", sub=me)
    assert c.patch(f"{URL}/{event.id}", {"version": 1, "title": "Alice"}, format="json").status_code == 200
    bob = c.patch(f"{URL}/{event.id}", {"version": 1, "description": "Bob"}, format="json")
    assert bob.status_code == 409
    assert bob.json()["error"]["code"] == "version_conflict"
    assert bob.json()["error"]["details"]["current_version"] == 2
    assert c.get(f"{URL}/{event.id}").json()["title"] == "Alice"


@pytest.mark.django_db
def test_patch_requires_version_and_something_to_change(client_as, make_event):
    me = uuid.uuid4()
    event = make_event(me)
    c = client_as("organizer", sub=me)
    assert c.patch(f"{URL}/{event.id}", {"title": "x"}, format="json").status_code == 400
    assert c.patch(f"{URL}/{event.id}", {"version": 1}, format="json").status_code == 400
