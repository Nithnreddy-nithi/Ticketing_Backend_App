"""Token verification. Same rules as the User Service's own decoder, but keys
come from the cached JWKS instead of a database.

Checks, in order (cheapest and most attacker-controlled first):
  1. Header parses and names a kid; alg is in OUR allow-list.
  2. kid resolves to a published public key (JWKS cache).
  3. Signature, iss, aud, exp/iat (with leeway), required claims  -> PyJWT.
  4. Claim shapes we rely on: sub is a UUID, role is a known role.
Revocation is checked separately (revocation.py) because it needs Redis.
"""

import uuid

import jwt

from .app_settings import auth_setting
from .jwks import get_jwks_client

REQUIRED_CLAIMS = ["iss", "aud", "sub", "role", "jti", "iat", "exp"]


class TokenError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def verify_token(token: str) -> dict:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError:
        raise TokenError("token_invalid", "Access token invalid.") from None

    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        raise TokenError("token_invalid", "Access token invalid.")
    # Rejecting a foreign alg BEFORE any key lookup also means `alg: none`
    # tokens never cost us a JWKS refetch.
    if header.get("alg") not in auth_setting("ALGORITHMS"):
        raise TokenError("token_invalid", "Access token invalid.")

    key = get_jwks_client().get_key(kid)   # may raise JWKSUnavailable -> 503 upstream
    if key is None:
        raise TokenError("token_invalid", "Access token invalid.")

    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=auth_setting("ALGORITHMS"),
            audience=auth_setting("AUDIENCE"),
            issuer=auth_setting("ISSUER"),
            leeway=auth_setting("LEEWAY_SECONDS"),
            options={"require": REQUIRED_CLAIMS},
        )
    except jwt.ExpiredSignatureError:
        raise TokenError("token_expired", "Access token expired.") from None
    except jwt.InvalidTokenError:
        raise TokenError("token_invalid", "Access token invalid.") from None

    # A validly SIGNED token can still carry values our code would choke on
    # (e.g. after a bug in the issuer). Validate the shapes we depend on.
    try:
        uuid.UUID(str(claims["sub"]))
    except ValueError:
        raise TokenError("token_invalid", "Access token invalid.") from None
    if claims["role"] not in auth_setting("VALID_ROLES"):
        raise TokenError("token_invalid", "Access token invalid.")
    if not isinstance(claims["iat"], int):
        raise TokenError("token_invalid", "Access token invalid.")
    return claims
