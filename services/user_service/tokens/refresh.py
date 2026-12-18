"""Refresh tokens: opaque, single-use, rotated, with reuse detection.

    login ─► R1 ─refresh─► R2 ─refresh─► R3        (one family)
                  │
                  └─ R1 presented again later ─► REUSE ─► revoke R1..R3

Reuse means two parties hold the same token. We cannot tell which one is the
thief, so we end the whole family: the legitimate user logs in again, and the
attacker's copy dies with it.
"""

import hashlib
import logging
import secrets
import uuid
from dataclasses import asdict, dataclass
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from ticketing_common.errors import ApiError

from .access import issue_access_token
from .models import RefreshToken

logger = logging.getLogger(__name__)


class RefreshError(ApiError):
    status_code = status.HTTP_401_UNAUTHORIZED
    default_code = "refresh_invalid"
    default_detail = "Refresh token is invalid."


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    expires_in: int
    refresh_token: str
    refresh_expires_at: str
    token_type: str = "Bearer"

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ClientMeta:
    user_agent: str = ""
    ip_address: str | None = None


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _replay_key(token_hash: str) -> str:
    return f"refresh-replay:{token_hash}"


def _create_refresh(user, family_id, meta: ClientMeta) -> tuple[str, RefreshToken]:
    raw = secrets.token_urlsafe(32)  # 256 bits of randomness
    row = RefreshToken.objects.create(
        user=user,
        family_id=family_id,
        token_hash=hash_token(raw),
        expires_at=timezone.now() + timedelta(seconds=settings.REFRESH_TOKEN_TTL_SECONDS),
        user_agent=(meta.user_agent or "")[:256],
        ip_address=meta.ip_address,
    )
    return raw, row


def _pair(user, raw_refresh: str, row: RefreshToken) -> TokenPair:
    access, ttl = issue_access_token(user)
    return TokenPair(
        access_token=access,
        expires_in=ttl,
        refresh_token=raw_refresh,
        refresh_expires_at=row.expires_at.isoformat(),
    )


def issue_token_pair(user, meta: ClientMeta = ClientMeta()) -> TokenPair:
    """Login: start a brand-new family."""
    raw, row = _create_refresh(user, uuid.uuid4(), meta)
    return _pair(user, raw, row)


def _store_replay(token_hash: str, pair: TokenPair) -> None:
    try:
        cache.set(_replay_key(token_hash), pair.as_dict(), timeout=settings.REFRESH_REUSE_GRACE_SECONDS)
    except Exception:  # noqa: BLE001 - Redis down: lose the grace window, not the request
        logger.warning("could not store refresh replay entry", exc_info=True)


def _load_replay(token_hash: str) -> TokenPair | None:
    try:
        data = cache.get(_replay_key(token_hash))
    except Exception:  # noqa: BLE001
        logger.warning("could not read refresh replay entry", exc_info=True)
        return None
    return TokenPair(**data) if data else None


def rotate_refresh_token(raw: str, meta: ClientMeta = ClientMeta()) -> TokenPair:
    token_hash = hash_token(raw)
    reused_family = None

    with transaction.atomic():
        # FOR UPDATE: two concurrent refreshes with the same token are
        # serialised. The second waits here until the first commits, then
        # sees used_at set instead of also minting a successor (a fork).
        try:
            current = RefreshToken.objects.select_for_update().select_related("user").get(token_hash=token_hash)
        except RefreshToken.DoesNotExist:
            raise RefreshError() from None

        now = timezone.now()
        if current.revoked_at is not None:
            raise RefreshError("Refresh token has been revoked.", code="refresh_revoked")
        if current.expires_at <= now:
            raise RefreshError("Refresh token has expired.", code="refresh_expired")
        if not current.user.is_active:
            raise RefreshError("Account is disabled.", code="user_inactive")

        if current.used_at is None:
            raw_next, row_next = _create_refresh(current.user, current.family_id, meta)
            current.used_at = now
            current.replaced_by = row_next
            current.save(update_fields=["used_at", "replaced_by"])
            pair = _pair(current.user, raw_next, row_next)
            # Written BEFORE commit on purpose: a waiting concurrent request
            # acquires the row lock only after we commit, and must find this.
            _store_replay(token_hash, pair)
            return pair

        # Already used. Legit race (second tab) or theft?
        within_grace = (now - current.used_at).total_seconds() <= settings.REFRESH_REUSE_GRACE_SECONDS
        if within_grace and (replay := _load_replay(token_hash)) is not None:
            return replay  # idempotent: same pair the first request received

        RefreshToken.objects.filter(family_id=current.family_id, revoked_at__isnull=True).update(
            revoked_at=now, revoked_reason="reuse_detected"
        )
        reused_family = current.family_id
        # NOTE: no `raise` inside this block. Raising here would roll back the
        # revocation we just wrote, and the thief's token would stay alive.

    logger.warning("refresh token reuse detected; family revoked", extra={"family_id": str(reused_family)})
    raise RefreshError("Refresh token reuse detected; please log in again.", code="refresh_reused")


def revoke_family(raw: str, *, reason: str = "logout") -> bool:
    """Logout. Idempotent: unknown or already-revoked tokens are not an error."""
    row = RefreshToken.objects.filter(token_hash=hash_token(raw)).only("family_id").first()
    if row is None:
        return False
    RefreshToken.objects.filter(family_id=row.family_id, revoked_at__isnull=True).update(
        revoked_at=timezone.now(), revoked_reason=reason
    )
    return True
