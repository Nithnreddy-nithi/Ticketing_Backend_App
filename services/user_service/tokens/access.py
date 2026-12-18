"""Access tokens: short-lived RS256 JWTs.

Claims
  iss  who issued it        -> verifiers reject tokens from anyone else
  aud  who it is for        -> a token minted for another system is useless here
  sub  user UUID            -> the only identity other services ever see
  role customer|organizer|admin
  jti  unique token id      -> log correlation, future per-token deny-list
  iat  issued-at (seconds)  -> compared against revocation cut-offs
  exp  iat + ACCESS_TOKEN_TTL
Header: alg=RS256, typ=JWT, kid=<signing key id>  -> tells verifiers which public key to use
"""

import time
import uuid

import jwt
from django.conf import settings

from .keys import get_active_signing_key, get_public_key

REQUIRED_CLAIMS = ["iss", "aud", "sub", "role", "jti", "iat", "exp"]


def issue_access_token(user) -> tuple[str, int]:
    kid, private_key = get_active_signing_key()
    now = int(time.time())
    ttl = settings.ACCESS_TOKEN_TTL_SECONDS
    payload = {
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
        "sub": str(user.pk),
        "role": user.role,
        "jti": str(uuid.uuid4()),
        "iat": now,
        "exp": now + ttl,
    }
    token = jwt.encode(payload, private_key, algorithm=settings.JWT_ALGORITHM, headers={"kid": kid})
    return token, ttl


def decode_access_token(token: str) -> dict:
    """Verify and decode. Raises jwt.InvalidTokenError (or a subclass) on any problem.

    Order of operations matters:
      1. Read the header WITHOUT trusting it, only to find `kid`.
      2. Look the key up in OUR store. An attacker-supplied kid that we don't
         know simply fails; we never fetch keys from URLs in the token (jku/x5u).
      3. Decode with algorithms=["RS256"] fixed by us, not taken from the token.
         This blocks `alg: none` and the RS256->HS256 confusion attack.
    """
    header = jwt.get_unverified_header(token)
    kid = header.get("kid")
    if not kid:
        raise jwt.InvalidTokenError("missing kid")
    public_key = get_public_key(kid)
    if public_key is None:
        raise jwt.InvalidTokenError("unknown kid")
    return jwt.decode(
        token,
        public_key,
        algorithms=[settings.JWT_ALGORITHM],
        audience=settings.JWT_AUDIENCE,
        issuer=settings.JWT_ISSUER,
        leeway=settings.JWT_LEEWAY_SECONDS,
        options={"require": REQUIRED_CLAIMS},
    )
