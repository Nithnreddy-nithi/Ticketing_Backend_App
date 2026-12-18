from django.core.management.base import BaseCommand, CommandError

from tokens import keys
from tokens.models import SigningKey


class Command(BaseCommand):
    help = "Signing-key rotation steps: generate | activate [--force] | prune | status"

    def add_arguments(self, parser):
        parser.add_argument("step", choices=["generate", "activate", "prune", "status"])
        parser.add_argument("--force", action="store_true", help="activate before JWKS caches have refreshed")

    def handle(self, *args, step, force, **options):
        try:
            if step == "generate":
                key = keys.generate_next_key()
                self.stdout.write(f"generated NEXT key {key.kid}; activate after JWKS max-age has passed")
            elif step == "activate":
                key = keys.activate_next_key(force=force)
                self.stdout.write(f"ACTIVE key is now {key.kid}")
            elif step == "prune":
                self.stdout.write(f"pruned: {keys.prune_retired_keys() or 'nothing'}")
        except keys.KeyRotationError as exc:
            raise CommandError(str(exc)) from exc
        for k in SigningKey.objects.order_by("created_at"):
            self.stdout.write(f"  {k.kid:<20} {k.status:<8} created={k.created_at:%Y-%m-%d %H:%M:%S}")
