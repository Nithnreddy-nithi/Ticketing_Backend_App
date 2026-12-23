"""Consumer entry points (wired in settings.TICKETING_EVENTS["CONSUMERS"]).

Thin wrappers: run the projection logic, and translate Elasticsearch OUTAGES
into TransientError so the consumer waits and retries in place instead of
burning the queue's delivery limit and dead-lettering good messages.
"""

import functools
import logging

from ticketing_events.consumer import TransientError

from . import projections
from .es import is_transient

logger = logging.getLogger(__name__)


def _transient_aware(fn):
    @functools.wraps(fn)
    def wrapper(envelope):
        try:
            outcome = fn(envelope)
        except Exception as exc:
            if is_transient(exc):
                raise TransientError(f"elasticsearch unavailable: {type(exc).__name__}") from exc
            raise
        logger.info("catalogue event applied", extra={"event_type": envelope["event_type"],
                                                      "aggregate_id": envelope["aggregate_id"], "outcome": outcome})
        return outcome

    return wrapper


handle_show_published = _transient_aware(projections.apply_show_published)
handle_show_cancelled = _transient_aware(projections.apply_show_cancelled)
handle_event_changed = _transient_aware(projections.apply_event_changed)      # event.published + event.updated
handle_event_cancelled = _transient_aware(projections.apply_event_cancelled)
