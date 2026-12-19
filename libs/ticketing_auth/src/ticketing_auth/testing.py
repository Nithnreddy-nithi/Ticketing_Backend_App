"""Test helpers so services can test authenticated endpoints WITHOUT running
the User Service: generate a throwaway RSA key, mint tokens with it, and
preload the JWKS client with the matching public key.

    from ticketing_auth.testing import install_test_keys, make_token
    install_test_keys()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {make_token(role='organizer')}")

Never import this module from production code.
"""

import time
import uuid
from functools import lru_cache

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from .app_settings import auth_setting
from .jwks import JWKSClient, _Snapshot, set_jwks_client

TEST_KID = "test-key-1"


@lru_cache(maxsize=4)
def fake_private_key(kid: str = TEST_KID):
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def fake_jwks(*kids: str) -> dict:
    keys = []
    for kid in kids or (TEST_KID,):
        jwk = RSAAlgorithm.to_jwk(fake_private_key(kid).public_key(), as_dict=True)
        jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
        keys.append(jwk)
    return {"keys": keys}


def install_test_keys(*kids: str, clock=time.time) -> JWKSClient:
    """Replace the process-wide JWKS client with one that already knows the test keys."""
    client = JWKSClient(clock=clock)
    now = clock()
    client._snapshot = _Snapshot.build(fake_jwks(*kids), fetched_at=now, fresh_until=now + 10**9)
    client._last_forced = float("inf")  # never refetch: tests must not touch the network
    set_jwks_client(client)
    return client


def make_token(
    *,
    sub=None,
    role: str = "customer",
    kid: str = TEST_KID,
    iat: int | None = None,
    ttl: int = 300,
    iss: str | None = None,
    aud: str | None = None,
    drop: tuple[str, ...] = (),
    **extra,
) -> str:
    now = int(time.time()) if iat is None else iat
    claims = {
        "iss": iss or auth_setting("ISSUER"),
        "aud": aud or auth_setting("AUDIENCE"),
        "sub": str(sub or uuid.uuid4()),
        "role": role,
        "jti": str(uuid.uuid4()),
        "iat": now,
        "exp": now + ttl,
        **extra,
    }
    for name in drop:
        claims.pop(name, None)
    return jwt.encode(claims, fake_private_key(kid), algorithm="RS256", headers={"kid": kid})
