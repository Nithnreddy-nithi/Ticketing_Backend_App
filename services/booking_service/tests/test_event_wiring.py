"""Wiring test: catches configuration mistakes that unit tests miss.

Phase 8 found that Search and Booking had been missing "ticketing_events" in
INSTALLED_APPS since Phase 7: their consumers would have crashed on the first
message because processed_messages didn't exist. This test makes such a
mistake fail CI instead.
"""

import pytest
from django.apps import apps
from django.db import connection
from django.utils.module_loading import import_string
from ticketing_events.consumer import consumers_config
from ticketing_events.topology import QUEUES


def test_ticketing_events_app_is_installed():
    assert apps.is_installed("ticketing_events")


@pytest.mark.django_db
def test_dedupe_and_outbox_tables_exist():
    tables = set(connection.introspection.table_names())
    assert {"processed_messages", "outbox_messages"} <= tables


def test_every_configured_queue_exists_in_the_topology_and_every_handler_imports():
    for queue, handlers in consumers_config().items():
        assert queue in QUEUES, f"{queue} is not declared in ticketing_events.topology"
        for event_type, path in handlers.items():
            assert callable(import_string(path)), f"{event_type} → {path} does not import"
