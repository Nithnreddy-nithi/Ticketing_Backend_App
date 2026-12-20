from django.core.management.base import BaseCommand

from ticketing_events.consumer import consumer_from_settings


class Command(BaseCommand):
    help = "Consume this service's queue (settings.TICKETING_EVENTS['CONSUMER_QUEUE'])."

    def handle(self, *args, **options):
        consumer_from_settings().run_forever()
