from django.core.management.base import BaseCommand, CommandError

from ticketing_events.consumer import consumer_from_settings


class Command(BaseCommand):
    help = "Consume one of this service's queues (settings.TICKETING_EVENTS)."

    def add_arguments(self, parser):
        parser.add_argument("--queue", help="required when the service consumes more than one queue")

    def handle(self, *args, queue=None, **options):
        try:
            consumer = consumer_from_settings(queue)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        consumer.run_forever()
