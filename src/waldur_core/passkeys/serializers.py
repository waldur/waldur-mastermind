from django.db.models import Count
from rest_framework import serializers

from waldur_core.core import contributions
from waldur_core.core.enums import ReauthenticationAction
from waldur_core.passkeys import policy
from waldur_core.passkeys.models import PasskeyCredential


class PasskeyCredentialSerializer(serializers.ModelSerializer):
    """List / retrieve. Every field here is public by nature — a WebAuthn
    public key and credential id are not secrets — but nothing beyond what the
    UI needs is exposed."""

    is_orphaned = serializers.BooleanField(read_only=True)
    revoked_by_username = serializers.ReadOnlyField(source="revoked_by.username")

    class Meta:
        model = PasskeyCredential
        fields = (
            "uuid",
            "name",
            "aaguid",
            "transports",
            "attachment",
            "rp_id",
            "is_backup_eligible",
            "is_backed_up",
            "is_discoverable",
            "is_user_verified",
            "is_orphaned",
            "created",
            "last_used_at",
            "use_count",
            "is_active",
            "revoked_at",
            "revoked_by_username",
            "revocation_reason",
        )
        read_only_fields = fields


class PasskeyCredentialUpdateSerializer(serializers.ModelSerializer):
    """Rename. The name is the only user-editable property of a credential."""

    class Meta:
        model = PasskeyCredential
        fields = ("name",)


class PasskeyRevokeSerializer(serializers.Serializer):
    reason = serializers.CharField(required=False, allow_blank=True, default="")


class PasskeyStaffRevokeSerializer(serializers.Serializer):
    """Staff revoking somebody else's credential.

    The reason is mandatory here, unlike self-revocation: taking away another
    person's authenticator is an action they will need explained, and the
    audit event is the only place that explanation can live.
    """

    reason = serializers.CharField(allow_blank=False, trim_whitespace=True)

    def validate_reason(self, value):
        if len(value.strip()) < 3:
            raise serializers.ValidationError(
                "Please give a reason for revoking this passkey."
            )
        return value.strip()


class PasskeyRegistrationFinishSerializer(serializers.Serializer):
    ceremony = serializers.UUIDField()
    name = serializers.CharField(max_length=150)
    credential = serializers.JSONField()


class PasskeyAssertionFinishSerializer(serializers.Serializer):
    ceremony = serializers.UUIDField()
    credential = serializers.JSONField()


class PasskeyMfaBeginSerializer(serializers.Serializer):
    ceremony = serializers.UUIDField()


class PasskeyCeremonyOptionsSerializer(serializers.Serializer):
    ceremony = serializers.UUIDField()
    options = serializers.JSONField()


class PasskeyTokenSerializer(serializers.Serializer):
    token = serializers.CharField()


class PasskeyReauthenticationBeginSerializer(serializers.Serializer):
    action = serializers.ChoiceField(
        choices=ReauthenticationAction.choices,
        help_text="The change the grant will be for.",
    )


class PasskeyReauthenticationFinishSerializer(serializers.Serializer):
    action = serializers.ChoiceField(
        choices=ReauthenticationAction.choices,
        help_text="The change the grant is for.",
    )
    ceremony = serializers.UUIDField()
    credential = serializers.JSONField()


def load_user_passkey_counts(users, ctx) -> dict[int, int]:
    """Active passkey count per user, in one query."""
    user_ids = [user.pk for user in users]
    if not user_ids:
        return {}
    return dict(
        PasskeyCredential.objects.filter(user_id__in=user_ids, is_active=True)
        .order_by()
        .values_list("user_id")
        .annotate(count=Count("id"))
    )


# Reported as False/0 rather than hidden when passkeys are disabled, so the
# frontend has one shape to render regardless of deployment config.
USER_PASSKEYS = contributions.Contribution(
    key="passkeys.user_passkeys",
    load=load_user_passkey_counts,
    visible=lambda _ctx: policy.is_enabled(),
    fields={
        "has_passkey": contributions.Projection(
            serializers.BooleanField(read_only=True),
            get=lambda count: count > 0,
            default=False,
        ),
        "passkey_count": contributions.Projection(
            serializers.IntegerField(read_only=True),
            default=0,
        ),
    },
)
