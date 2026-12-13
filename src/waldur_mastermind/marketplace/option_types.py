"""Marketplace-owned offering option types.

``option_types.autodiscover()`` imports this module. Types whose rules depend
on marketplace catalog or resource concepts (existing-resource references and
derived-limit formulas/sums) are declared here so catalog serializers and
order validation invoke them solely through the ``option_types`` runners.
"""

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.serializers import (
    RESOURCE_REFERENCE_FIELD_TYPE,
    ResourceReferenceField,
)
from waldur_mastermind.marketplace.catalog.options import (
    derived_limits,
    resource_references,
)
from waldur_mastermind.marketplace.option_registry import (
    OptionType,
    PairedResourceOption,
)
from waldur_mastermind.marketplace.option_registry.builtins import NumberOption
from waldur_mastermind.marketplace.resources import option_references


class ResourceReference(OptionType, name=RESOURCE_REFERENCE_FIELD_TYPE):
    """A picker of existing marketplace resources belonging to the provider."""

    value_field = ResourceReferenceField
    stores_cleaned = True
    exclusive_config_key = "resource_reference_config"

    def field_kwargs(self, name, option, *, stored, trust_provider_end):
        return {"config": option.get("resource_reference_config")}

    def check_definition(self, attrs):
        if not attrs.get("resource_reference_config"):
            raise serializers.ValidationError(
                {
                    "resource_reference_config": _(
                        "Choose the offerings whose resources this input accepts."
                    )
                }
            )
        return attrs

    def can_seed_from(self, resource_option, order_option):
        # A reference to existing resources takes the ordered value only from
        # an order option that checked it by the same rules; anything else in
        # the order's attributes was never looked up.
        return order_option.get("type") == self.name and (
            order_option.get("resource_reference_config")
            == resource_option.get("resource_reference_config")
        )

    def check_offering(self, options, customer, *, resource_options):
        resource_references.check_offering_references(options, customer)

    def check_in_project(
        self,
        options,
        attributes,
        project,
        *,
        enforce_limits,
        provider=None,
        user=None,
        stored=None,
    ):
        return option_references.check_resource_references(
            options,
            attributes,
            project,
            provider=provider,
            user=user,
            stored=stored,
        )

    def provider_text(self, label, option, value, order):
        return option_references.format_resource_reference_option(label, value)

    def check_without_project(self, options, values):
        for name in option_references.get_resource_reference_options(options):
            if values.get(name) or options[name].get("required"):
                raise serializers.ValidationError(
                    {
                        name: _(
                            "A reference to existing resources cannot be "
                            "requested through a call."
                        )
                    }
                )


class ComponentFormula(
    NumberOption, PairedResourceOption, name=derived_limits.FORMULA_TYPE
):
    """A numeric input from which one or more component limits are derived."""

    def check_order_options(self, options):
        for name, option in (options or {}).items():
            if option.get("type") == self.name and not option.get(
                "component_formula_config"
            ):
                raise serializers.ValidationError(
                    {
                        "options": _(
                            "Option %s: component_formula_config is required "
                            "for component_formula type."
                        )
                        % name
                    }
                )
        derived_limits.validate_derived_options(options)

    def pair(self, resource_options, order_options):
        return derived_limits.pair_resource_options(resource_options, order_options)

    def ordered_values(self, resource_options, attributes):
        attributes = attributes or {}
        return {
            name: attributes[name]
            for name, option in (resource_options or {}).items()
            if isinstance(option, dict)
            and option.get("type") == self.name
            and name in attributes
        }


class ComponentSum(OptionType, name=derived_limits.SUM_TYPE):
    """Calculated from the order's limits; the customer never fills it in."""

    takes_input = False
    stored_with_values = False

    def check_definition(self, attrs):
        if not attrs.get("component_sum_config"):
            raise serializers.ValidationError(
                "component_sum_config is required for component_sum type"
            )
        return attrs
