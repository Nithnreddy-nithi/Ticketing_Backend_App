"""Thin pika helpers: connection + a publisher that waits for broker confirms."""

import json
import logging

import pika
from django.conf import settings
from pika.exceptions import AMQPError

from .topology import declare_topology

logger = logging.getLogger(__name__)


class PublishError(Exception):
    """The broker did not confirm the message (nack, unroutable, connection lost)."""


def connect() -> pika.BlockingConnection:
    params = pika.URLParameters(settings.RABBITMQ_URL)
    params.heartbeat = 30                     # detect dead TCP connections
    params.blocked_connection_timeout = 30    # broker under memory/disk alarm → fail, don't hang forever
    params.connection_attempts = 1
    params.socket_timeout = 5
    return pika.BlockingConnection(params)


class ConfirmingPublisher:
    """Publishes with PUBLISHER CONFIRMS: basic_publish returns only after the
    broker has taken responsibility for the message (written it to its queues).
    Without confirms, a message can vanish if the broker crashes right after
    accepting the TCP bytes, and we'd mark it published anyway.
    """

    def __init__(self):
        self.connection = None
        self.channel = None

    def open(self):
        if self.channel is None or self.channel.is_closed:
            self.connection = connect()
            self.channel = self.connection.channel()
            self.channel.confirm_delivery()
            declare_topology(self.channel)
        return self

    def close(self):
        try:
            if self.connection and self.connection.is_open:
                self.connection.close()
        except AMQPError:  # pragma: no cover
            pass
        self.connection = self.channel = None

    def publish(self, *, exchange: str, routing_key: str, envelope: dict) -> None:
        self.open()
        body = json.dumps(envelope, separators=(",", ":")).encode()
        props = pika.BasicProperties(
            content_type="application/json",
            delivery_mode=pika.DeliveryMode.Persistent,   # survive a broker restart
            message_id=envelope["event_id"],
            type=envelope["event_type"],
            correlation_id=envelope.get("correlation_id"),
            app_id=envelope.get("producer"),
        )
        try:
            # mandatory=True: if NO queue is bound for this routing key, the
            # broker returns the message → UnroutableError, not a silent drop.
            self.channel.basic_publish(exchange, routing_key, body, properties=props, mandatory=True)
        except pika.exceptions.UnroutableError as exc:
            raise PublishError(f"unroutable: {exchange}/{routing_key}") from exc
        except pika.exceptions.NackError as exc:
            raise PublishError("broker nacked the message") from exc
        except AMQPError as exc:
            self.close()
            raise PublishError(f"connection problem: {type(exc).__name__}") from exc
