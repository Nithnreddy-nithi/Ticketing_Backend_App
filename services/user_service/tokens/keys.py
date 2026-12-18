"""Signing-key management: generation, encryption at rest, rotation, JWKS.

Safe rotation order (verifiers cache JWKS for JWKS_MAX_AGE_SECONDS):
  1. generate_next_key()   -> key appears in JWKS, signs nothing
  2. wait >= JWKS_MAX_AGE  -> every verifier has refreshed its cache
  3. activate_next_key()   -> new key signs; old one becomes RETIRED
  4. wait >= access TTL    -> no unexpired token signed by the old key exists
  5. prune_retired_keys()  -> old key leaves JWKS
"""

import logging
import secrets
from datetime import timedelta
from functools import lru_cache

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from jwt.algorithms import RSAAlgorithm

from .models import SigningKey

logger = logging.getLogger(__name__)
PUBLISHED = [SigningKey.Status.NEXT, SigningKey.Status.ACTIVE, SigningKey.Status.RETIRED]


class KeyRotationError(Exception):
    pass


def _fernet() -> Fernet:
    return Fernet(settings.SIGNING_KEY_ENCRYPTION_KEY.encode())


def _new_kid() -> str:
    # Date prefix for humans reading logs, random suffix for uniqueness.
    return f"{timezone.now():%Y%m%d}-{secrets.token_hex(4)}"


def _build_key(status: str) -> SigningKey:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=settings.RSA_KEY_SIZE)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),  # we encrypt with Fernet instead
    )
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo
    )
    now = timezone.now()
    return SigningKey(
        kid=_new_kid(),
        private_key_encrypted=_fernet().encrypt(private_pem),
        public_key_pem=public_pem.decode(),
        status=status,
        created_at=now,
        activated_at=now if status == SigningKey.Status.ACTIVE else None,
    )


def ensure_active_key() -> SigningKey:
    """Bootstrap: guarantee an ACTIVE key exists. Safe to run on every start.

    If two replicas start together, both may see "no active key" and both
    INSERT. The partial unique index rejects the second; we then read the
    winner's key. No lock or leader election needed.
    """
    existing = SigningKey.objects.filter(status=SigningKey.Status.ACTIVE).first()
    if existing:
        return existing
    key = _build_key(SigningKey.Status.ACTIVE)
    try:
        with transaction.atomic():
            key.save(force_insert=True)
        logger.info("bootstrapped active signing key", extra={"kid": key.kid})
        return key
    except IntegrityError:
        return SigningKey.objects.get(status=SigningKey.Status.ACTIVE)


def generate_next_key() -> SigningKey:
    if SigningKey.objects.filter(status=SigningKey.Status.NEXT).exists():
        raise KeyRotationError("A NEXT key already exists; activate it first.")
    key = _build_key(SigningKey.Status.NEXT)
    key.save(force_insert=True)
    logger.info("generated next signing key", extra={"kid": key.kid})
    return key


def activate_next_key(*, force: bool = False) -> SigningKey:
    with transaction.atomic():
        keys = {k.status: k for k in SigningKey.objects.select_for_update().exclude(status=SigningKey.Status.RETIRED)}
        nxt = keys.get(SigningKey.Status.NEXT)
        if nxt is None:
            raise KeyRotationError("No NEXT key to activate; generate one first.")
        published_for = (timezone.now() - nxt.created_at).total_seconds()
        if published_for < settings.JWKS_MAX_AGE_SECONDS and not force:
            raise KeyRotationError(
                f"NEXT key published {published_for:.0f}s ago; verifiers may cache JWKS for "
                f"{settings.JWKS_MAX_AGE_SECONDS}s. Wait, or pass force=True."
            )
        now = timezone.now()
        current = keys.get(SigningKey.Status.ACTIVE)
        if current is not None:
            # Order matters: retire first, otherwise the partial unique index
            # sees two ACTIVE rows for a moment and rejects the UPDATE.
            current.status, current.retired_at = SigningKey.Status.RETIRED, now
            current.save(update_fields=["status", "retired_at"])
        nxt.status, nxt.activated_at = SigningKey.Status.ACTIVE, now
        nxt.save(update_fields=["status", "activated_at"])
    logger.info("activated signing key", extra={"kid": nxt.kid})
    return nxt


def prune_retired_keys() -> list[str]:
    # A token signed just before retirement lives ACCESS_TOKEN_TTL more, and
    # verifiers allow JWT_LEEWAY on exp. After that the key verifies nothing.
    horizon = timezone.now() - timedelta(
        seconds=settings.ACCESS_TOKEN_TTL_SECONDS + settings.JWT_LEEWAY_SECONDS
    )
    stale = SigningKey.objects.filter(status=SigningKey.Status.RETIRED, retired_at__lt=horizon)
    kids = list(stale.values_list("kid", flat=True))
    stale.delete()
    if kids:
        logger.info("pruned retired signing keys", extra={"kids": kids})
    return kids


# ---------------------------------------------------------------- runtime use
# Decrypting + parsing a PEM costs ~1 ms; a kid's key material never changes,
# so caching by kid is safe. (A pruned kid lingering in this cache is harmless:
# every token it signed is already expired.)


@lru_cache(maxsize=16)
def _private_key_for(kid: str, encrypted: bytes):
    pem = _fernet().decrypt(encrypted)
    return serialization.load_pem_private_key(pem, password=None)


def get_active_signing_key():
    """Returns (kid, private_key). One indexed query per call (login/refresh only)."""
    key = SigningKey.objects.filter(status=SigningKey.Status.ACTIVE).first()
    if key is None:
        key = ensure_active_key()
    return key.kid, _private_key_for(key.kid, bytes(key.private_key_encrypted))


@lru_cache(maxsize=32)
def _public_key_from_pem(pem: str):
    return serialization.load_pem_public_key(pem.encode())


def get_public_key(kid: str):
    pem = (
        SigningKey.objects.filter(kid=kid, status__in=PUBLISHED).values_list("public_key_pem", flat=True).first()
    )
    return _public_key_from_pem(pem) if pem else None


def public_jwks() -> dict:
    keys = []
    for key in SigningKey.objects.filter(status__in=PUBLISHED).order_by("created_at"):
        jwk = RSAAlgorithm.to_jwk(_public_key_from_pem(key.public_key_pem), as_dict=True)
        jwk.update({"kid": key.kid, "alg": key.algorithm, "use": "sig"})
        keys.append(jwk)
    return {"keys": keys}
