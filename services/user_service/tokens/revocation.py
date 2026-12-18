"""Session revocation: the one place that decides what "log this user out everywhere" means."""

import logging

from django.contrib.auth import get_user_model
from django.utils import timezone

from .models import RefreshToken

logger = logging.getLogger(__name__)


def revoke_all_sessions(user, *, reason: str):
    """Revoke every refresh token and cut off every access token issued so far.

    Call inside the caller's transaction so the cut-off commits atomically with
    the change that caused it (password, role, status).

    Why whole seconds: JWT `iat` is an integer. With a microsecond cut-off of
    12:00:00.400, a fresh login at 12:00:00.900 gets iat=12:00:00, which is
    < 12:00:00.400, so the NEW token would be rejected. Flooring the cut-off
    to 12:00:00 accepts it. The price: a token issued earlier in that same
    second also survives. That window of at most 1 s is accepted and documented.

    Phase 7 adds: write `user.tokens_revoked {user_id, revoked_before}` to the
    outbox here, so Event/Search/Booking learn about the cut-off.
    """
    now = timezone.now()
    cutoff = now.replace(microsecond=0)
    get_user_model().objects.filter(pk=user.pk).update(tokens_valid_after=cutoff)
    user.tokens_valid_after = cutoff
    revoked = RefreshToken.objects.filter(user_id=user.pk, revoked_at__isnull=True).update(
        revoked_at=now, revoked_reason=reason
    )
    logger.info(
        "sessions revoked",
        extra={"user_id": str(user.pk), "reason": reason, "refresh_tokens_revoked": revoked},
    )
    return cutoff
