from django.core.management.base import BaseCommand

from ticketing_events.rabbit import connect
from ticketing_events.topology import QUEUES, declare_topology


class Command(BaseCommand):
    help = "Create exchanges, queues, bindings and dead-letter queues (idempotent)."

    def handle(self, *args, **options):
        connection = connect()
        declare_topology(connection.channel())
        connection.close()
        for queue in QUEUES:
            self.stdout.write(f"  {queue}  (+ {queue}.dlq)")
