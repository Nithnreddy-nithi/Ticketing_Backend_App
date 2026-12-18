"""DRF authentication for the User Service's OWN endpoints.

Other services verify tokens with claims only (Phase 5). The User Service owns
the user table, so it can afford one extra primary-key lookup and get
stronger guarantees: deactivation and revocation take effect instantly here,
and `request.user.role` comes from the database, not from a possibly stale claim.
"""

import jwt
from django.contrib.auth import get_user_model
from rest_framework import exceptions
from rest_framework.authentication import BaseAuthentication, get_authorization_header

from .access import decode_access_token


class JWTAuthentication(BaseAuthentication):
    keyword = b"bearer"

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if not parts or parts[0].lower() != self.keyword:
            return None  # not our scheme: let other authenticators (or anonymous) apply
        if len(parts) != 2:
            raise exceptions.AuthenticationFailed("Malformed Authorization header.", code="token_malformed")

        try:
            claims = decode_access_token(parts[1].decode("ascii"))
        except jwt.ExpiredSignatureError:
            raise exceptions.AuthenticationFailed("Access token expired.", code="token_expired") from None
        except (jwt.InvalidTokenError, UnicodeDecodeError):
            raise exceptions.AuthenticationFailed("Access token invalid.", code="token_invalid") from None

        user = get_user_model().objects.filter(pk=claims["sub"]).first()
        if user is None or not user.is_active:
            raise exceptions.AuthenticationFailed("User inactive or deleted.", code="user_inactive")
        cutoff = user.tokens_valid_after
        if cutoff is not None and claims["iat"] < cutoff.timestamp():
            raise exceptions.AuthenticationFailed("Access token revoked.", code="token_revoked")
        return user, claims

    def authenticate_header(self, request):
        # Returning a challenge makes DRF answer 401 (not 403) when auth fails.
        return 'Bearer realm="ticketing"'
