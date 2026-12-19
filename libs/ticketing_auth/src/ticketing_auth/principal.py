"""The authenticated caller, built ONLY from token claims.

Other services have no users table (ADR-001, data ownership), so request.user
is not a Django model here. It carries exactly what the token proves:
an id (UUID) and a role. Anything else about the user (email, name) belongs to
the User Service and is not available, by design.
"""

import uuid
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class TokenUser:
    id: uuid.UUID
    role: str
    claims: Mapping = field(default_factory=dict, repr=False, compare=False)

    # DRF and Django code (throttles, permissions, logging) duck-type on these.
    is_authenticated = True
    is_anonymous = False
    is_active = True   # an inactive user's tokens are revoked by the User Service

    @classmethod
    def from_claims(cls, claims: dict) -> "TokenUser":
        return cls(id=uuid.UUID(str(claims["sub"])), role=claims["role"], claims=MappingProxyType(dict(claims)))

    @property
    def pk(self) -> uuid.UUID:
        return self.id

    @property
    def is_customer(self) -> bool:
        return self.role == "customer"

    @property
    def is_organizer(self) -> bool:
        return self.role == "organizer"

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def __str__(self) -> str:
        return f"TokenUser({self.id}, {self.role})"
