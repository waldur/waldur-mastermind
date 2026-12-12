"""The Kubernetes cluster option types.

``option_types.autodiscover()`` imports this module. Catalog and orders run
these types' rules through the option_types runners, so they never name this
app.
"""

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.builtin_option_types import WithPolicy
from waldur_mastermind.common.option_types import PairedResourceOption
from waldur_mastermind.marketplace_k8s import egress, sites
from waldur_mastermind.marketplace_k8s.constants import (
    K8S_CLUSTER_CONFIG_FIELD_TYPE,
    K8S_EGRESS_RULES_FIELD_TYPE,
)
from waldur_mastermind.marketplace_k8s.fields import K8sConfigField, K8sEgressRulesField
from waldur_mastermind.marketplace_k8s.serializers import (
    K8sDefaultConfigurationSerializer,
)

# Worker bounds a provider sets as a pair; the maximum may not be below the
# minimum.
WORKER_BOUNDS = (
    ("minimal_worker_vcpus", "maximal_worker_vcpus"),
    ("minimal_worker_ram_gb", "maximal_worker_ram_gb"),
    ("min_workers_per_site", "max_workers_per_site"),
)


class K8sClusterConfig(WithPolicy, name=K8S_CLUSTER_CONFIG_FIELD_TYPE):
    """A Kubernetes cluster ordered on OpenStack sites."""

    value_field = K8sConfigField
    Policy = K8sDefaultConfigurationSerializer
    # load_balancer is left out: clusters ordered before it existed lack it
    # and had one, which a rule on a flag would read as unticked.
    visible_if_keys = ("install_longhorn", "topology")

    def check_definition(self, attrs):
        # default_configs is optional; without it, the frontend shows
        # configuration warnings.
        default_configs = attrs.get("default_configs") or {}
        if sites.is_provider_fixed(default_configs):
            try:
                attrs["default_configs"][sites.FIXED_SITES_KEY] = (
                    sites.validate_fixed_sites_policy(attrs["default_configs"])
                )
            except serializers.ValidationError as e:
                raise serializers.ValidationError({"default_configs": e.detail})
        for minimum_key, maximum_key in WORKER_BOUNDS:
            minimum = default_configs.get(minimum_key)
            maximum = default_configs.get(maximum_key)
            if minimum and maximum and maximum < minimum:
                raise serializers.ValidationError(
                    {
                        "default_configs": {
                            maximum_key: _("The maximum must not be below the minimum.")
                        }
                    }
                )
        return attrs

    def check_value(self, value, option):
        # A cluster on the provider's fixed sites is checked against those
        # sites and their flavors, which the field cannot see.
        sites.check_cluster_sites(value, option)

    def check_offering(self, options, customer, *, resource_options):
        sites.check_offering_sites(options, customer, resource_options=resource_options)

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
        return sites.check_k8s_clusters(
            options, attributes, project, enforce_limits=enforce_limits
        )

    def check_without_project(self, options, values):
        for name in self.project_checked_options(options):
            if values.get(name) is not None:
                raise serializers.ValidationError(
                    {
                        "attributes": {
                            name: _(
                                "A cluster on sites or VPCs the customer picks cannot "
                                "be requested through a call."
                            )
                        }
                    }
                )

    def project_checked_options(self, options):
        return sites.project_checked_options(options)


class K8sEgressRules(
    WithPolicy, PairedResourceOption, name=K8S_EGRESS_RULES_FIELD_TYPE
):
    """The outbound destinations of a cluster: a resource option that takes
    its value from the cluster configuration ordered."""

    value_field = K8sEgressRulesField

    def check_order_options(self, options):
        egress.validate_order_options(options)

    def pair(self, resource_options, order_options):
        return egress.pair_resource_options(resource_options, order_options)

    def ordered_values(self, resource_options, attributes):
        return egress.ordered_egress_rules(resource_options, attributes)

    def backfill(self, offering):
        return egress.existing_resource_values(offering)
