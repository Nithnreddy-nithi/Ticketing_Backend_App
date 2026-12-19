import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from ticketing_auth.jwks import set_jwks_client
from ticketing_auth.testing import install_test_keys, make_token


@pytest.fixture(autouse=True)
def test_keys():
    """Every test runs with throwaway RSA keys preloaded: no User Service, no network."""
    cache.clear()
    client = install_test_keys()
    yield client
    set_jwks_client(None)
    cache.clear()


@pytest.fixture
def client_as():
    def _client(role="customer", **claims):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {make_token(role=role, **claims)}")
        return c

    return _client


# ------------------------------------------------------------------ domain factories (Phase 6)
import uuid as _uuid
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone


def future(hours=24, minutes=0):
    return timezone.now() + timedelta(hours=hours, minutes=minutes)


LAYOUT = [
    {"code": "A", "name": "Floor", "category_code": "PLATINUM",
     "rows": [{"label": "1", "seat_from": 1, "seat_to": 10}, {"label": "2", "seat_from": 1, "seat_to": 10}]},
    {"code": "B", "name": "Balcony", "category_code": "GOLD",
     "rows": [{"label": "1", "seat_from": 1, "seat_to": 30}]},
]
PRICES = {"PLATINUM": Decimal("4999.00"), "GOLD": Decimal("1499.00")}


@pytest.fixture
def org_id():
    return _uuid.uuid4()


@pytest.fixture
def category(db):
    from events.models import Category

    return Category.objects.create(slug="music", name="Music")


@pytest.fixture
def make_venue(db):
    from events.services import create_venue

    def _make(organizer_id, name="Arena", sections=LAYOUT):
        return create_venue(organizer_id=organizer_id, name=name, city="Bengaluru", sections=sections)

    return _make


@pytest.fixture
def make_event(db, category):
    from events.services import create_event, publish_event

    def _make(organizer_id, published=False, title="Coldplay Live"):
        event = create_event(organizer_id=organizer_id, category=category, title=title)
        return publish_event(event_id=event.id) if published else event

    return _make


@pytest.fixture
def make_show(db):
    from events.services import create_show

    def _make(event, venue, starts=None, hours=3, prices=PRICES):
        starts = starts or future(48)
        return create_show(event_id=event.id, venue=venue, starts_at=starts,
                           ends_at=starts + timedelta(hours=hours), prices=prices)

    return _make
