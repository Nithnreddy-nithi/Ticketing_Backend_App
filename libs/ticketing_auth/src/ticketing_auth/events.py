"""Event handlers owned by the auth library (Phase 7).

Wired in each service's settings:
    TICKETING_EVENTS = {"HANDLERS": {"user.tokens_revoked": "ticketing_auth.events.handle_tokens_revoked"}}
"""

from .revocation import record_revocation


def handle_tokens_revoked(envelope: dict) -> None:
    """User Service said: reject this user's tokens issued before `revoked_before`.

    Idempotent and order-independent: record_revocation keeps the LATEST
    cut-off, so duplicates and out-of-order deliveries change nothing.
    """
    payload = envelope["payload"]
    record_revocation(payload["user_id"], int(payload["revoked_before"]))
