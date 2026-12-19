"""Decentralised authentication for every service except the User Service.

    Authorization: Bearer <JWT>
        │
        ▼
    JWTAuthentication ── verifier.verify_token ── jwks.JWKSClient (cached public keys)
        │                                    └─ revocation.is_revoked (Redis cut-off)
        ▼
    request.user = TokenUser(id, role)      ← built from claims; no user table, no HTTP call

Only the User Service can create tokens (it holds the private keys). This
library can only check them.
"""

__version__ = "0.1.0"
