from django.core.management.base import BaseCommand

from ticketing_events.relay import prune_published


class Command(BaseCommand):
    help = "Delete outbox rows published more than N days ago (default 7)."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=7)

    def handle(self, *args, days, **options):
        self.stdout.write(f"deleted {prune_published(days)} published outbox rows")
