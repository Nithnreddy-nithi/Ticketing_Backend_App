from django.apps import AppConfig


class TicketingEventsConfig(AppConfig):
    """A reusable Django app: every service that lists it in INSTALLED_APPS gets
    its OWN outbox_messages / processed_messages tables in its OWN database."""

    name = "ticketing_events"
    label = "ticketing_events"
    default_auto_field = "django.db.models.BigAutoField"
