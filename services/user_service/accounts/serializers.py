from django.contrib.auth import password_validation
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from .models import Role, User, normalize_email

# Argon2 cost grows with input length; an uncapped password field lets one
# request with a 1 MB "password" burn a CPU core. 128 is plenty.
PASSWORD_MAX_LENGTH = 128


def _validate_password(password, user):
    try:
        password_validation.validate_password(password, user=user)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(list(exc.messages)) from exc


class RegisterSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    password = serializers.CharField(write_only=True, trim_whitespace=False, max_length=PASSWORD_MAX_LENGTH)
    full_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    # Note: no `role` field. Unknown input keys are ignored, so a client
    # sending {"role": "admin"} simply gets a customer account.

    def validate(self, attrs):
        candidate = User(email=normalize_email(attrs["email"]), full_name=attrs.get("full_name", ""))
        try:
            _validate_password(attrs["password"], candidate)
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({"password": exc.detail}) from exc
        return attrs


class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "email", "full_name", "role", "is_active", "date_joined"]
        # Email changes need ownership proof (verification mail) -> out of scope.
        read_only_fields = ["id", "email", "role", "is_active", "date_joined"]


class PasswordChangeSerializer(serializers.Serializer):
    current_password = serializers.CharField(trim_whitespace=False, max_length=PASSWORD_MAX_LENGTH)
    new_password = serializers.CharField(trim_whitespace=False, max_length=PASSWORD_MAX_LENGTH)


class AdminUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = [
            "id", "email", "full_name", "role", "is_active",
            "date_joined", "updated_at", "last_login", "tokens_valid_after",
        ]
        read_only_fields = fields


class AdminUserStatusSerializer(serializers.Serializer):
    is_active = serializers.BooleanField()


class RoleChangeSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=Role.choices)
