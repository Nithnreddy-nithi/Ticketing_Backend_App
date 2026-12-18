import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class SigningKey(models.Model):
    """An RSA key pair used to sign access tokens.

    Lifecycle:  NEXT --activate--> ACTIVE --activate(next)--> RETIRED --prune--> (deleted)
      NEXT    : published in JWKS, not used for signing yet (verifiers learn it)
      ACTIVE  : signs every new token. Exactly one (partial unique index).
      RETIRED : no longer signs; stays in JWKS until its tokens have expired.
    """

    class Status(models.TextChoices):
        NEXT = "next"
        ACTIVE = "active"
        RETIRED = "retired"

    kid = models.CharField(primary_key=True, max_length=64)
    algorithm = models.CharField(max_length=10, default="RS256")
    # PKCS#8 PEM encrypted with Fernet (AES-128-CBC + HMAC). A database dump
    # or backup alone is not enough to forge tokens; the attacker also needs
    # SIGNING_KEY_ENCRYPTION_KEY, which lives only in the environment.
    private_key_encrypted = models.BinaryField()
    public_key_pem = models.TextField()
    status = models.CharField(max_length=10, choices=Status.choices, db_index=True)
    created_at = models.DateTimeField(default=timezone.now)
    activated_at = models.DateTimeField(null=True, blank=True)
    retired_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "signing_keys"
        constraints = [
            # Partial unique indexes: "at most one row WHERE status = 'active'".
            # Two containers bootstrapping at once cannot both create one.
            models.UniqueConstraint(
                fields=["status"], condition=models.Q(status="active"), name="signing_keys_one_active"
            ),
            models.UniqueConstraint(
                fields=["status"], condition=models.Q(status="next"), name="signing_keys_one_next"
            ),
        ]

    def __str__(self):
        return f"{self.kid} ({self.status})"


class RefreshToken(models.Model):
    """One link in a rotation chain. The raw token is never stored.

    family_id groups every token descended from one login. Rotation consumes
    a token (used_at) and links it to its successor (replaced_by). Presenting
    a consumed token again = reuse = probable theft -> revoke the family.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # A real FK is fine HERE: same service, same database.
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="refresh_tokens")
    family_id = models.UUIDField(db_index=True)
    # SHA-256 hex of the raw token. A plain fast hash is enough: the input is
    # 256 random bits, so there is nothing to brute-force (unlike passwords).
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_reason = models.CharField(max_length=32, blank=True)
    replaced_by = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="replaces"
    )
    user_agent = models.CharField(max_length=256, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        db_table = "refresh_tokens"
        indexes = [
            # "revoke everything for user X that is still live"
            models.Index(fields=["user", "revoked_at"], name="refresh_user_revoked_idx"),
            # cleanup job (Phase 17): delete expired rows
            models.Index(fields=["expires_at"], name="refresh_expires_idx"),
        ]

    def __str__(self):
        return f"refresh {self.id} family={self.family_id}"
