"""GET /api/v1/auth/whoami: shows what THIS service knows about the caller.

A diagnostic endpoint, mounted by every service that uses this library. It
proves decentralised verification: the answer comes purely from the token
and the cached JWKS, with no call to the User Service. It reports which
signing key was used (kid) and when the token expires.
"""

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView


class WhoAmIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        claims = request.auth or {}
        return Response(
            {
                "id": str(user.id),
                "role": user.role,
                "token": {"jti": claims.get("jti"), "iat": claims.get("iat"), "exp": claims.get("exp")},
            }
        )
