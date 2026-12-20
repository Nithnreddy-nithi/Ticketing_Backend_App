"""Session revocation: the one place that decides what "log this user out everywhere" means."""

import logging

from django.contrib.auth import get_user_model
from django.utils import timezone

from ticketing_events.outbox import record_event

from .models import RefreshToken

logger = logging.getLogger(__name__)


def revoke_all_sessions(user, *, reason: str):
    """Revoke every refresh token and cut off every access token issued so far.

    MUST run inside the caller's transaction (record_event enforces it), so the
    cut-off and its outbox event commit atomically with the change that caused it.

    Why whole seconds: JWT `iat` is an integer. With a microsecond cut-off of
    12:00:00.400, a fresh login at 12:00:00.900 gets iat=12:00:00, which is
    < 12:00:00.400, so the NEW token would be rejected. Flooring the cut-off
    to 12:00:00 accepts it. The price: a token issued earlier in that same
    second also survives. That window of at most 1 s is accepted and documented.

    Also writes `user.tokens_revoked` to the outbox (Phase 7), so the other
    services learn about the cut-off within about a second.
    """
    now = timezone.now()
    cutoff = now.replace(microsecond=0)
    get_user_model().objects.filter(pk=user.pk).update(tokens_valid_after=cutoff)
    user.tokens_valid_after = cutoff
    revoked = RefreshToken.objects.filter(user_id=user.pk, revoked_at__isnull=True).update(
        revoked_at=now, revoked_reason=reason
    )
    # Tell Event/Search/Booking, in the SAME transaction (outbox). The users
    # table has no version column; the cut-off itself only ever grows, so its
    # Unix time is a natural, monotonic aggregate_version.
    record_event(
        "user.tokens_revoked",
        aggregate_type="user",
        aggregate_id=user.pk,
        aggregate_version=int(cutoff.timestamp()),
        payload={"user_id": str(user.pk), "revoked_before": int(cutoff.timestamp()), "reason": reason},
    )
    logger.info(
        "sessions revoked",
        extra={"user_id": str(user.pk), "reason": reason, "refresh_tokens_revoked": revoked},
    )
    return cutoff
