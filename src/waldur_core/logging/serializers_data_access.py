"""Serializers for user data access log entries."""

from rest_framework import serializers

from waldur_core.logging.models import UserDataAccessLog

# Re-export AccessorType from model for convenience
AccessorTypeEnum = UserDataAccessLog.AccessorType


class AccessorUserSerializer(serializers.Serializer):
    """Serializer for accessor user details (staff/support view only)."""

    uuid = serializers.UUIDField()
    username = serializers.CharField()
    full_name = serializers.CharField()


class TargetUserSerializer(serializers.Serializer):
    """Serializer for target user whose data was accessed."""

    uuid = serializers.UUIDField()
    username = serializers.CharField()
    full_name = serializers.CharField()


class GlobalUserDataAccessLogSerializer(serializers.Serializer):
    """
    Extended serializer for global admin endpoint.

    Includes full details plus target user information.
    Staff/support only - always shows full accessor details.
    """

    uuid = serializers.UUIDField()
    timestamp = serializers.DateTimeField()
    accessor_type = serializers.ChoiceField(choices=AccessorTypeEnum.CHOICES)
    accessed_fields = serializers.ListField(child=serializers.CharField())
    user = TargetUserSerializer(source="target_user")
    accessor = AccessorUserSerializer()
    ip_address = serializers.IPAddressField(allow_null=True)
    context = serializers.DictField()
