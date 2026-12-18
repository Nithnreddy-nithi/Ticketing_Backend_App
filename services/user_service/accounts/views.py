from rest_framework import generics, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import services
from .models import User
from .permissions import IsAdminRole
from .serializers import (
    AdminUserSerializer,
    AdminUserStatusSerializer,
    PasswordChangeSerializer,
    RegisterSerializer,
    RoleChangeSerializer,
    UserSerializer,
)
from .throttling import FailOpenScopedRateThrottle


class RegisterView(APIView):
    # Public endpoint: don't even try to parse a bearer token. Otherwise a
    # client sending a stale token here would get 401 instead of registering
    # (the throttle reads request.user, which triggers authentication).
    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [FailOpenScopedRateThrottle]
    throttle_scope = "register"

    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = services.register_user(**serializer.validated_data)
        return Response(UserSerializer(user).data, status=status.HTTP_201_CREATED)


class MeView(generics.RetrieveUpdateAPIView):
    serializer_class = UserSerializer
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "patch", "options"]

    def get_object(self):
        return self.request.user


class PasswordChangeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = PasswordChangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.change_password(user=request.user, **serializer.validated_data)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminUserListView(generics.ListAPIView):
    serializer_class = AdminUserSerializer
    permission_classes = [IsAuthenticated, IsAdminRole]

    def get_queryset(self):
        qs = User.objects.order_by("date_joined", "id")  # stable order for pagination
        params = self.request.query_params
        if role := params.get("role"):
            qs = qs.filter(role=role)
        if (active := params.get("is_active")) in {"true", "false"}:
            qs = qs.filter(is_active=active == "true")
        if email := params.get("email"):
            qs = qs.filter(email__icontains=email.strip().lower())
        return qs


class AdminUserDetailView(APIView):
    permission_classes = [IsAuthenticated, IsAdminRole]

    def get(self, request, user_id):
        user = generics.get_object_or_404(User, pk=user_id)
        return Response(AdminUserSerializer(user).data)

    def patch(self, request, user_id):
        generics.get_object_or_404(User, pk=user_id)
        serializer = AdminUserStatusSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = services.set_user_active(
            actor=request.user, target_id=user_id, is_active=serializer.validated_data["is_active"]
        )
        return Response(AdminUserSerializer(user).data)


class AdminUserRoleView(APIView):
    permission_classes = [IsAuthenticated, IsAdminRole]

    def patch(self, request, user_id):
        generics.get_object_or_404(User, pk=user_id)
        serializer = RoleChangeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = services.change_role(actor=request.user, target_id=user_id, role=serializer.validated_data["role"])
        return Response(AdminUserSerializer(user).data)
