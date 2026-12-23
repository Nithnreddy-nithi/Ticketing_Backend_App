from django.core.management.base import BaseCommand

from catalog.es import alias, ensure_index, first_index


class Command(BaseCommand):
    help = "Create the search index and alias if missing (idempotent; run at container start)."

    def handle(self, *args, **options):
        created = ensure_index()
        self.stdout.write(f"{'created' if created else 'exists'}: alias {alias()} → {first_index()}")
