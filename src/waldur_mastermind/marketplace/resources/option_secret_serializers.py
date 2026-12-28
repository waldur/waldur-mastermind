"""Request and response shapes of a resource's secret options (``option_secrets``)."""

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.enums import SecretSources
from waldur_mastermind.marketplace.catalog.options import secret_options


class ResourceOptionSecretStatusSerializer(serializers.Serializer):
    """Whether an option's secret is set. Never the secret itself."""

    is_set = serializers.BooleanField()
    # A field named like an attribute of the base class.
    source = serializers.ChoiceField(  # ty: ignore[invalid-assignment]
        choices=SecretSources.choices,
        allow_null=True,
        help_text=_("Who set it: the customer or the provider. Null when not set."),
    )
    modified = serializers.DateTimeField(
        allow_null=True, help_text=_("When it was last set. Null when not set.")
    )


OPTION_SECRETS_HELP_TEXT = _(
    "Whether each secret option of the offering is set, by option name. Never "
    "the value; the reveal_option_secret action returns it to whom may read it."
)


def serialize_secret_statuses(statuses) -> dict:
    return {
        name: ResourceOptionSecretStatusSerializer(status).data
        for name, status in statuses.items()
    }


class ResourceOptionSecretNameSerializer(serializers.Serializer):
    option_name = serializers.CharField(
        max_length=255, help_text=_("Name of a secret option of the offering.")
    )

    def validate_option_name(self, value):
        resource = self.context["resource"]
        policy = secret_options.secret_policy(resource.offering, value)
        if policy is None:
            raise serializers.ValidationError(
                _("The offering has no secret option of this name.")
            )
        self.policy = policy
        return value


class ResourceOptionSecretSetSerializer(ResourceOptionSecretNameSerializer):
    value = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
        help_text=_(
            "The secret, checked against the option's length limits; on a "
            "single line unless the option is multiline. Never returned."
        ),
    )

    def validate(self, attrs):
        try:
            self.policy.clean(attrs["value"])
        except serializers.ValidationError as e:
            raise serializers.ValidationError({"value": e.detail})
        return attrs


class ResourceOptionSecretValueSerializer(serializers.Serializer):
    option_name = serializers.CharField()
    value = serializers.CharField(help_text=_("The secret in plain text."))
