from django.core.management.base import BaseCommand

from ticketing_events.relay import OutboxRelay


class Command(BaseCommand):
    help = "Publish committed outbox rows to RabbitMQ (runs forever; --once for a single batch)."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--batch-size", type=int, default=100)
        parser.add_argument("--interval", type=float, default=1.0, help="seconds between polls when idle")

    def handle(self, *args, once, batch_size, interval, **options):
        relay = OutboxRelay(batch_size=batch_size)
        if once:
            self.stdout.write(str(relay.run_once()))
            relay.publisher.close()
        else:
            relay.run_forever(poll_interval=interval)
