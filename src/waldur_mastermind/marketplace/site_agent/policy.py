"""The site agent's side of an offering's agent configuration.

catalog stores ``Offering.agent_configuration`` and asks the policy it
declares in ``waldur_mastermind.marketplace.catalog.agent_configuration``
everything else; this is that policy, registered in
``MarketplaceConfig.ready()``.
"""

from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_mastermind.marketplace.catalog import permissions as catalog_permissions
from waldur_mastermind.marketplace.enums import SITE_AGENT_OFFERING
from waldur_mastermind.marketplace.site_agent import (
    agent_configuration as site_agent_configuration,
)
from waldur_mastermind.marketplace.site_agent import (
    serializers as site_agent_serializers,
)


class SiteAgentConfigurationPolicy:
    def field(self, **kwargs):
        return site_agent_configuration.AgentConfigurationSerializer(**kwargs)

    def check_type(self, offering_type, value):
        site_agent_serializers.refuse_agent_configuration_of_other_types(
            offering_type, value
        )

    def complete(self, offering, value):
        return site_agent_configuration.with_first_role_settings(offering, value)

    def validate(self, offering_type, value, component_types):
        site_agent_serializers.validate_agent_configuration_scope(
            offering_type, value, component_types
        )

    def authorize(self, request, offering, customer, old, new):
        site_agent_serializers.validate_agent_configuration_trust(
            request, offering, customer, old, new
        )

    def record_change(self, offering, user):
        site_agent_configuration.record_change(offering, user)

    def export(self, request, offering):
        if (
            offering.type == SITE_AGENT_OFFERING
            and offering.agent_configuration
            and catalog_permissions.can_see_secret_options(request, offering)
        ):
            # Holds no secrets, as the serializer refuses them, but it is
            # still shown only to who may see the integration settings.
            return offering.agent_configuration
        return None

    def import_prepare(self, offering, value, plugin_options, warnings):
        if value is not None and offering.type != SITE_AGENT_OFFERING:
            warnings.append(
                _(
                    "The agent configuration was not imported: %(type)s offerings have none."
                )
                % {"type": offering.type}
            )
            value = None
        if offering.type == SITE_AGENT_OFFERING and plugin_options is not None:
            # An export made before the settings moved still carries them here.
            # With no configuration of its own, the export's legacy settings are
            # merged into the offering's current one rather than replacing it.
            base = value
            if base is None:
                base = offering.agent_configuration if offering.pk else {}
            legacy = [
                key
                for key in site_agent_configuration.LEGACY_PLUGIN_OPTIONS_SETTINGS
                if key in plugin_options
            ]
            plugin_options, moved = site_agent_configuration.move_legacy_plugin_options(
                plugin_options, base or {}
            )
            if moved != (base or {}):
                value = moved
            if legacy and not site_agent_configuration.takes_legacy_settings(
                base or {}
            ):
                warnings.append(
                    _(
                        "SLURM settings were not imported, as the agent "
                        "configuration uses another backend: %(keys)s"
                    )
                    % {"keys": ", ".join(legacy)}
                )
        return plugin_options, value

    def import_validate(self, offering, value, component_types):
        configuration_serializer = (
            site_agent_configuration.AgentConfigurationSerializer(data=value)
        )
        if not configuration_serializer.is_valid():
            raise rf_exceptions.ValidationError(
                {"agent_configuration": configuration_serializer.errors}
            )
        site_agent_serializers.validate_agent_configuration_scope(
            offering.type, configuration_serializer.validated_data, component_types
        )
        return configuration_serializer.validated_data


def follow_component_renamed(offering, old_type, new_type):
    site_agent_configuration.follow_component_changes(offering, {old_type: new_type})


def follow_components_removed(offering, types):
    site_agent_configuration.follow_component_changes(offering, dict.fromkeys(types))
