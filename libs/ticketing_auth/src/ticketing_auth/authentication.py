"""DRF authentication class for Event, Search and Booking.

    REST_FRAMEWORK = {"DEFAULT_AUTHENTICATION_CLASSES": ["ticketing_auth.authentication.JWTAuthentication"]}

Outcomes:
  no / non-Bearer header -> None (anonymous; permissions decide)
  bad token              -> 401 token_invalid | token_expired | token_malformed | token_revoked
  keys unobtainable      -> 503 auth_unavailable  (NOT 401: the client's token may be fine;
                                                   telling it "unauthenticated" would log users out)
  good token             -> (TokenUser, claims)
"""

from rest_framework import exceptions, status
from rest_framework.authentication import BaseAuthentication, get_authorization_header

from .jwks import JWKSUnavailable
from .principal import TokenUser
from .revocation import is_revoked
from .verifier import TokenError, verify_token


class AuthUnavailable(exceptions.APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "auth_unavailable"
    default_detail = "Authentication is temporarily unavailable. Retry shortly."


class JWTAuthentication(BaseAuthentication):
    keyword = b"bearer"

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if not parts or parts[0].lower() != self.keyword:
            return None
        if len(parts) != 2:
            raise exceptions.AuthenticationFailed("Malformed Authorization header.", code="token_malformed")
        try:
            token = parts[1].decode("ascii")
        except UnicodeDecodeError:
            raise exceptions.AuthenticationFailed("Access token invalid.", code="token_invalid") from None

        try:
            claims = verify_token(token)
        except TokenError as exc:
            raise exceptions.AuthenticationFailed(exc.message, code=exc.code) from None
        except JWKSUnavailable:
            raise AuthUnavailable() from None

        if is_revoked(claims):
            raise exceptions.AuthenticationFailed("Access token revoked.", code="token_revoked")
        return TokenUser.from_claims(claims), claims

    def authenticate_header(self, request):
        return 'Bearer realm="ticketing"'
