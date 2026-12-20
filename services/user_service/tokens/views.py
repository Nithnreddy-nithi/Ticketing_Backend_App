from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.models import update_last_login
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.http import require_GET
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from ticketing_common.errors import ApiError

from accounts.permissions import IsAdminRole
from accounts.throttling import FailOpenScopedRateThrottle

from . import keys
from .models import SigningKey
from .refresh import ClientMeta, issue_token_pair, revoke_family, rotate_refresh_token
from .revocation import revoke_all_sessions
from .serializers import KeyRotationSerializer, LoginSerializer, RefreshSerializer


def _client_meta(request) -> ClientMeta:
    # REMOTE_ADDR only. Trusting X-Forwarded-For needs a known proxy chain,
    # which we don't have yet (no gateway). Revisit when one is added.
    return ClientMeta(user_agent=request.META.get("HTTP_USER_AGENT", ""), ip_address=request.META.get("REMOTE_ADDR"))


class LoginView(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [FailOpenScopedRateThrottle]
    throttle_scope = "login"

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # ModelBackend: normalises email via get_by_natural_key, runs the
        # hasher even for unknown emails (equal timing -> no user enumeration),
        # rejects inactive users, and upgrades old (PBKDF2) hashes to Argon2.
        user = authenticate(request, **serializer.validated_data)
        if user is None:
            # One message for "no such user", "wrong password" and "disabled".
            raise ApiError("Invalid email or password.", code="invalid_credentials", status_code=401)
        pair = issue_token_pair(user, _client_meta(request))
        update_last_login(None, user)
        return Response(pair.as_dict())


class RefreshView(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [FailOpenScopedRateThrottle]
    throttle_scope = "refresh"

    def post(self, request):
        serializer = RefreshSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        pair = rotate_refresh_token(serializer.validated_data["refresh_token"], _client_meta(request))
        return Response(pair.as_dict())


class LogoutView(APIView):
    # Possessing the refresh token is the proof; this must work even after
    # the access token expired, or users could never log out of a stale tab.
    authentication_classes: list = []
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = RefreshSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        revoke_family(serializer.validated_data["refresh_token"], reason="logout")
        return Response(status=status.HTTP_204_NO_CONTENT)


class LogoutAllView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        with transaction.atomic():   # cut-off + refresh revocation + outbox event: all or nothing
            revoke_all_sessions(request.user, reason="logout_all")
        return Response(status=status.HTTP_204_NO_CONTENT)


class SigningKeyAdminView(APIView):
    permission_classes = [IsAuthenticated, IsAdminRole]

    def get(self, request):
        return Response({"keys": _key_summaries()})

    def post(self, request):
        serializer = KeyRotationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        action, force = serializer.validated_data["action"], serializer.validated_data["force"]
        try:
            if action == "generate":
                keys.generate_next_key()
            elif action == "activate":
                keys.activate_next_key(force=force)
            else:
                keys.prune_retired_keys()
        except keys.KeyRotationError as exc:
            raise ApiError(str(exc), code="key_rotation_conflict", status_code=409) from exc
        return Response({"keys": _key_summaries()})


def _key_summaries():
    return [
        {
            "kid": k.kid,
            "status": k.status,
            "created_at": k.created_at,
            "activated_at": k.activated_at,
            "retired_at": k.retired_at,
        }
        for k in SigningKey.objects.order_by("created_at")
    ]


@require_GET
def jwks_view(request):
    """Public keys only. Cacheable by verifiers and any HTTP cache in between."""
    response = JsonResponse(keys.public_jwks())
    response["Cache-Control"] = f"public, max-age={settings.JWKS_MAX_AGE_SECONDS}"
    return response
