from django.core.management.base import BaseCommand

from tokens.keys import ensure_active_key


class Command(BaseCommand):
    help = "Create an ACTIVE signing key if none exists (safe to run on every container start)."

    def handle(self, *args, **options):
        key = ensure_active_key()
        self.stdout.write(self.style.SUCCESS(f"active signing key: {key.kid}"))
