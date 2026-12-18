from rest_framework import serializers

from accounts.serializers import PASSWORD_MAX_LENGTH


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    password = serializers.CharField(trim_whitespace=False, max_length=PASSWORD_MAX_LENGTH)


class RefreshSerializer(serializers.Serializer):
    refresh_token = serializers.CharField(max_length=128)


class KeyRotationSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["generate", "activate", "prune"])
    force = serializers.BooleanField(default=False)
