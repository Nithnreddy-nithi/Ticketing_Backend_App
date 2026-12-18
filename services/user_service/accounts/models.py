import uuid

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone


class Role(models.TextChoices):
    CUSTOMER = "customer", "Customer"
    ORGANIZER = "organizer", "Organizer"
    ADMIN = "admin", "Admin"


def normalize_email(email: str | None) -> str:
    """Whole address lower-cased.

    Django's BaseUserManager.normalize_email lower-cases only the domain
    (RFC 5321 says local parts may be case-sensitive). No real mail provider
    treats them that way, and "Alice@x.com" vs "alice@x.com" being two
    accounts is a support nightmare, so we fold the whole thing.
    """
    return (email or "").strip().lower()


class UserManager(BaseUserManager):
    use_in_migrations = True

    def _create_user(self, email, password, **extra):
        email = normalize_email(email)
        if not email:
            raise ValueError("Email is required")
        user = self.model(email=email, **extra)
        user.set_password(password)  # None -> unusable password
        user.save(using=self._db)
        return user

    def create_user(self, email, password=None, **extra):
        extra.setdefault("role", Role.CUSTOMER)
        return self._create_user(email, password, **extra)

    def create_superuser(self, email, password=None, **extra):
        # Used by `manage.py createsuperuser`: the only way to mint an admin.
        extra["role"] = Role.ADMIN
        return self._create_user(email, password, **extra)

    def get_by_natural_key(self, email):
        # ModelBackend.authenticate() calls this: makes login case-insensitive.
        return self.get(email=normalize_email(email))


class User(AbstractBaseUser):
    # UUID, not a sequential int: this ID leaves the service (JWT `sub`,
    # Booking.user_id, Event.organizer_id). Sequential IDs leak user counts
    # and invite enumeration (/users/1, /users/2, ...).
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(max_length=254, unique=True)
    full_name = models.CharField(max_length=150, blank=True)
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.CUSTOMER, db_index=True)
    is_active = models.BooleanField(default=True)
    # Access tokens issued (iat) before this instant are rejected. Set on
    # password change, deactivation, role change, logout-all. Stored with
    # whole-second precision because JWT `iat` is whole seconds.
    tokens_valid_after = models.DateTimeField(null=True, blank=True)
    date_joined = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    # inherited from AbstractBaseUser: password (hash string), last_login

    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS: list[str] = []

    objects = UserManager()

    class Meta:
        db_table = "users"
        constraints = [
            # Defence in depth: application code normalises, the DB refuses
            # anything that slipped past (raw SQL, a future bulk import...).
            models.CheckConstraint(condition=models.Q(email=Lower("email")), name="users_email_lowercase"),
            models.CheckConstraint(condition=models.Q(role__in=Role.values), name="users_role_valid"),
        ]

    def __str__(self):
        return f"{self.email} ({self.role})"

    @property
    def is_admin(self) -> bool:
        return self.role == Role.ADMIN
