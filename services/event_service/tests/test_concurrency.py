"""Real races on a real PostgreSQL: threads + barrier, committed transactions.

Each test states the INVARIANT that must hold whatever the interleaving.
"""

import threading
import uuid
from datetime import timedelta

import pytest
from django.db import connection

from events import services
from events.models import Event, Show, Status

from .conftest import future

pytestmark = pytest.mark.django_db(transaction=True)


def race(n, fn):
    """Run fn(i) in n threads released at the same instant; return outcomes."""
    barrier = threading.Barrier(n)
    results = [None] * n

    def worker(i):
        try:
            barrier.wait()
            results[i] = ("ok", fn(i))
        except Exception as exc:  # noqa: BLE001
            results[i] = ("err", getattr(exc, "error_code", type(exc).__name__))
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_two_overlapping_shows_published_concurrently_only_one_wins(make_event, make_venue, make_show):
    """INVARIANT: no two published shows overlap at a venue.
    Different events, so they DON'T share a row lock. Only the exclusion
    constraint can arbitrate, and it does: the second waits, then fails."""
    me = uuid.uuid4()
    venue = make_venue(me)
    t = future(72)
    shows = [
        make_show(make_event(me, published=True, title="A"), venue, starts=t),
        make_show(make_event(me, published=True, title="B"), venue, starts=t + timedelta(hours=1)),
    ]
    outcomes = race(2, lambda i: services.publish_show(show_id=shows[i].id))
    assert sorted(o[0] for o in outcomes) == ["err", "ok"]
    assert ("err", "venue_double_booked") in outcomes
    assert Show.objects.filter(status=Status.PUBLISHED).count() == 1


def test_concurrent_publish_of_same_event_transitions_exactly_once(make_event):
    """INVARIANT: the draft→published transition happens once (version 1→2),
    even with 8 simultaneous publishers; all callers get success (idempotent)."""
    event = make_event(uuid.uuid4())
    outcomes = race(8, lambda i: services.publish_event(event_id=event.id).version)
    assert all(o == ("ok", 2) for o in outcomes)
    assert Event.objects.get(pk=event.id).version == 2


def test_concurrent_edits_with_same_version_one_wins_one_conflicts(make_event):
    """INVARIANT: no lost updates. Both read version 1; exactly one write lands."""
    event = make_event(uuid.uuid4())
    outcomes = race(2, lambda i: services.update_event(
        event_id=event.id, expected_version=1, changes={"title": f"writer-{i}"}).title)
    assert sorted(o[0] for o in outcomes) == ["err", "ok"]
    assert ("err", "version_conflict") in outcomes
    winner = next(o[1] for o in outcomes if o[0] == "ok")
    assert Event.objects.get(pk=event.id).title == winner


def test_cancel_event_racing_publish_show_never_leaves_a_published_show(make_event, make_venue, make_show):
    """INVARIANT: a cancelled event never has a published show.
    Both functions lock the EVENT row first, so they serialise:
      publish then cancel → cancel cascades over it
      cancel then publish → publish sees 'cancelled' and refuses."""
    for _ in range(5):  # several rounds: different interleavings
        me = uuid.uuid4()
        event = make_event(me, published=True)
        show = make_show(event, make_venue(me))
        race(2, lambda i: services.publish_show(show_id=show.id) if i == 0
             else services.cancel_event(event_id=event.id))
        show.refresh_from_db()
        event.refresh_from_db()
        assert event.status == Status.CANCELLED
        assert show.status == Status.CANCELLED
