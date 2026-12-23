from collections import defaultdict
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urlsplit

from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers

from waldur_core.core import contributions
from waldur_core.core import serializers as core_serializers
from waldur_core.core.permissions import has_support_access
from waldur_core.core.validators import BackendURLValidator
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    has_permission,
)
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.enums import (
    SITE_AGENT_OFFERING,
)
from waldur_mastermind.marketplace.site_agent import (
    agent_configuration as site_agent_configuration,
)
from waldur_mastermind.marketplace.site_agent import consistency, queries
from waldur_mastermind.marketplace.site_agent import models as site_agent_models
from waldur_mastermind.marketplace.site_agent import (
    permissions as site_agent_permissions,
)

AgentTypeName = Literal[
    "Order processing",
    "Usage reporting",
    "Glauth sync",
    "Resource sync",
    "Event processing",
    "unknown",
]


def refuse_agent_configuration_of_other_types(offering_type, agent_configuration):
    """An agent configuration belongs to a site agent offering only.

    Checked before the configuration itself is validated, so that one sent for
    another type is refused as such, not for the settings a backend lacks.
    """
    if offering_type != SITE_AGENT_OFFERING and agent_configuration:
        # An empty configuration is accepted, so that one left behind by a
        # switch to another offering type can be cleared.
        raise rf_exceptions.ValidationError(
            {
                "agent_configuration": _(
                    "Only site agent offerings have an agent configuration."
                )
            }
        )


def validate_agent_configuration_scope(
    offering_type, agent_configuration, component_types
):
    """An agent configuration belongs to a site agent offering, and its
    backend_components only to that offering's components."""
    refuse_agent_configuration_of_other_types(offering_type, agent_configuration)
    site_agent_configuration.validate_component_types(
        agent_configuration, component_types
    )


def validate_agent_configuration_trust(request, offering, customer, old, new):
    """Refuse a change to where the site agent connects or what it runs without
    OFFERING.UPDATE_AGENT_CONFIGURATION.

    That is a change of role backend, custom backends, an event setting or an
    agent setting that decides what the agent imports or removes, of a
    backend setting or component field the plugin catalogue marks sensitive, or
    of a backend setting the schemas of the backends in use do not declare
    (see trust_sensitive_changes); the rest of the configuration needs only the
    permission of the path writing it. Checked on the offering, or on its
    organization when the offering is being created.
    """
    changed = site_agent_configuration.trust_sensitive_changes(old, new)
    if not changed:
        return
    if offering is not None:
        allowed = site_agent_permissions.can_update_agent_configuration(
            request, offering
        )
    else:
        allowed = has_permission(
            request, PermissionEnum.UPDATE_OFFERING_AGENT_CONFIGURATION, customer
        )
    if not allowed:
        raise rf_exceptions.PermissionDenied(
            _(
                "You do not have permission to change where the site agent "
                "connects or what it runs: %(settings)s."
            )
            % {"settings": ", ".join(changed)}
        )


class IntegrationStatusSerializer(serializers.ModelSerializer):
    status = serializers.CharField(read_only=True, source="get_status_display")
    agent_type = serializers.SerializerMethodField()

    class Meta:
        model = site_agent_models.IntegrationStatus
        fields = (
            "agent_type",
            "status",
            "last_request_timestamp",
            "service_name",
        )

    def get_agent_type(
        self, integration_status: site_agent_models.IntegrationStatus
    ) -> AgentTypeName:
        agent_type_map = cast(
            dict[int, AgentTypeName],
            {k: v for k, v in site_agent_models.IntegrationStatus.AgentTypes.choices},
        )
        return agent_type_map.get(int(integration_status.agent_type), "unknown")


class IntegrationStatusDetailsSerializer(
    serializers.HyperlinkedModelSerializer, IntegrationStatusSerializer
):
    class Meta:
        model = site_agent_models.IntegrationStatus
        fields = (
            "agent_type",
            "status",
            "last_request_timestamp",
            "offering",
            "url",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-integration-status-detail",
            },
            "offering": {
                "lookup_field": "uuid",
                "view_name": "marketplace-provider-offering-detail",
            },
        }


def load_integration_statuses(offerings, ctx):
    """The site agents' integration statuses of each offering, for whom may
    update it; the others see null."""
    if ctx.request is None:
        return {}
    allowed = [
        offering
        for offering in offerings
        if catalog_utils.can_update_offering_in_any_scope(ctx.request, offering)
    ]
    statuses = defaultdict(list)
    for status in site_agent_models.IntegrationStatus.objects.filter(
        offering_id__in=[offering.pk for offering in allowed]
    ):
        statuses[status.offering_id].append(status)
    return {
        offering.pk: IntegrationStatusSerializer(statuses[offering.pk], many=True).data
        for offering in allowed
    }


OFFERING_INTEGRATION_STATUS = contributions.Contribution(
    key="site_agent.integration_status",
    load=load_integration_statuses,
    fields={
        "integration_status": contributions.Projection(
            contributions.ValueField(
                schema=IntegrationStatusSerializer(many=True, allow_null=True)
            )
        )
    },
)


class DeliveryProblemSerializer(serializers.Serializer):
    problem = serializers.ChoiceField(choices=queries.PROBLEM_CHOICES)
    reason = serializers.CharField()


# What the resource's site agent did not carry out; null for anyone but staff
# and support (as IsSupport decides it: a personal access token needs the scope
# too), as is integration_status for those who may not see it.
RESOURCE_DELIVERY_PROBLEMS = contributions.Contribution(
    key="site_agent.delivery_problems",
    load=lambda resources, ctx: queries.resources_problems(resources),
    visible=lambda ctx: ctx.request is not None and has_support_access(ctx.request),
    fields={
        "delivery_problems": contributions.Projection(
            contributions.ValueField(
                schema=DeliveryProblemSerializer(many=True, allow_null=True)
            )
        )
    },
)


class BackendResourceSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    project = serializers.SlugRelatedField(
        queryset=structure_models.Project.objects.all(), slug_field="uuid"
    )
    project_name = serializers.CharField(read_only=True, source="project.name")
    project_url = serializers.HyperlinkedRelatedField(
        source="project",
        lookup_field="uuid",
        view_name="project-detail",
        read_only=True,
    )

    offering = serializers.SlugRelatedField(
        queryset=catalog_models.Offering.objects.all(),
        slug_field="uuid",
    )
    offering_name = serializers.CharField(read_only=True, source="offering.name")
    offering_url = serializers.HyperlinkedRelatedField(
        source="offering",
        lookup_field="uuid",
        view_name="marketplace-public-offering-detail",
        read_only=True,
    )

    class Meta:
        model = site_agent_models.BackendResource
        fields = (
            "url",
            "uuid",
            "name",
            "created",
            "modified",
            "project",
            "project_name",
            "project_url",
            "offering",
            "offering_name",
            "offering_url",
            "backend_id",
            "backend_metadata",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
            },
        }
        view_name = "backend-resource-detail"


class BackendResourceImportSerializer(serializers.Serializer):
    plan = serializers.SlugRelatedField(
        queryset=catalog_models.Plan.objects.all(), slug_field="uuid", required=False
    )


# Using shortened "Request" name due to conflict resulting a `spectacular` error
class BackendResourceReqSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    offering = serializers.SlugRelatedField(
        queryset=catalog_models.Offering.objects.all(), slug_field="uuid", required=True
    )
    offering_name = serializers.CharField(read_only=True, source="offering.name")
    offering_url = serializers.HyperlinkedRelatedField(
        source="offering",
        lookup_field="uuid",
        view_name="marketplace-public-offering-detail",
        read_only=True,
    )

    class Meta:
        model = site_agent_models.BackendResourceRequest
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "started",
            "finished",
            "state",
            "offering",
            "offering_name",
            "offering_url",
            "error_message",
            "error_traceback",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
            },
        }
        view_name = "backend-resource-request-detail"
        read_only_fields = (
            "uuid",
            "state",
            "started",
            "finished",
            "error_message",
            "error_traceback",
        )


class BackendResourceRequestSetErredSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.ModelSerializer
):
    class Meta:
        model = site_agent_models.BackendResourceRequest
        fields = ("error_message", "error_traceback")
        protected_fields = ("error_message", "error_traceback")


def select_site_agent_offerings(
    service_provider,
    offering_uuids=None,
    backend_id=None,
    backend_id_startswith=None,
    strict=True,
):
    """The service provider's site agent offerings the selectors pick.

    Every selector given applies. With ``strict``, offerings named by UUID
    must all be the provider's site agent offerings, or the request is
    refused; otherwise a UUID that names none simply matches nothing, as a
    query filter does. Offerings picked by backend ID alone are those that
    match and are not archived.
    """
    offerings = catalog_models.Offering.objects.filter(
        customer=service_provider.customer, type=SITE_AGENT_OFFERING
    )
    if offering_uuids:
        named = offerings.filter(uuid__in=offering_uuids)
        # Use .hex for consistent UUID comparison (no dashes)
        found = {o.uuid.hex for o in named}
        invalid = {str(u) for u in offering_uuids if u.hex not in found}
        if invalid and strict:
            raise serializers.ValidationError(
                {
                    "offering_uuids": _(
                        "Invalid, non-SLURM, or unauthorized offerings: %s"
                    )
                    % invalid
                }
            )
        offerings = named
    if (backend_id or backend_id_startswith) and not offering_uuids:
        # An offering named by UUID is included as named, archived or not.
        offerings = offerings.exclude(state=catalog_models.Offering.States.ARCHIVED)
    if backend_id:
        offerings = offerings.filter(backend_id=backend_id)
    if backend_id_startswith:
        offerings = offerings.filter(backend_id__startswith=backend_id_startswith)
    return list(offerings.order_by("backend_id", "name"))


class SiteAgentOfferingSelectionSerializer(serializers.Serializer):
    """Which of the service provider's site agent offerings to include."""

    backend_id = serializers.CharField(
        required=False,
        allow_blank=False,
        help_text="Only the offering whose backend ID is exactly this.",
    )
    backend_id_startswith = serializers.CharField(
        required=False,
        allow_blank=False,
        help_text="Only offerings whose backend ID starts with this, such as "
        "every offering of one cluster.",
    )

    # Whether offerings named by UUID must all exist; see
    # select_site_agent_offerings.
    strict_uuids = True

    if TYPE_CHECKING:
        context: dict[str, Any]

    def selected_offerings(self, attrs, offering_uuids=None):
        service_provider = self.context.get("service_provider")
        if not service_provider:
            raise serializers.ValidationError("Service provider context is required.")
        offerings = select_site_agent_offerings(
            service_provider,
            offering_uuids,
            attrs.get("backend_id"),
            attrs.get("backend_id_startswith"),
            strict=self.strict_uuids,
        )
        self.context["validated_offerings"] = offerings
        return offerings


class SiteAgentConfigGenerationSerializer(SiteAgentOfferingSelectionSerializer):
    """Request serializer for site agent configuration generation."""

    offering_uuids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        required=False,
        help_text="Site agent offerings to include. With backend_id or "
        "backend_id_startswith, only those of them that match. At least one "
        "of the three is required.",
    )
    include_policy_settings = serializers.BooleanField(
        default=True,
        help_text="Include SLURM periodic usage policy settings in configuration",
    )
    # BackendURLValidator, not URLField: a site agent next to Waldur reaches
    # it by a Docker Compose or Kubernetes service name, such as
    # http://waldur-api:8080/api/, which has no top-level domain.
    waldur_api_url = serializers.CharField(
        required=False,
        allow_blank=True,
        validators=[BackendURLValidator(schemes=["http", "https"])],
        help_text="Waldur API URL (defaults to current server URL)",
    )
    timezone = serializers.CharField(
        required=False,
        default="UTC",
        help_text="Timezone for the site agent",
    )
    secret_format = serializers.ChoiceField(
        choices=["comment", "env"],
        default="comment",
        help_text=(
            "How a secret is left for the operator. 'comment': an empty value "
            "with a '# SECRET:' comment. 'env': a ${VARIABLE} reference, for "
            "filling the file in with envsubst or a similar tool; the agent does "
            "not expand variables itself. Offerings with no agent roles set keep "
            "the earlier placeholders in 'comment' format."
        ),
    )
    configuration_source = serializers.ChoiceField(
        choices=["local", "waldur"],
        default="local",
        help_text=(
            "Where the agent takes each offering's configuration from. 'local': "
            "the file holds all of it. 'waldur': the file holds only how to reach "
            "Waldur and the secrets, and the agent reads the rest from the "
            "offering's site_agent_config when it starts; include_policy_settings "
            "does not apply, as Waldur always serves them."
        ),
    )

    def validate_waldur_api_url(self, value):
        # The URL is written into the agent's configuration file; credentials
        # do not belong there, the agent authenticates with its token.
        if not value:
            return value
        parts = urlsplit(value)
        if "@" in parts.netloc:
            raise serializers.ValidationError(
                _("The URL must not contain a user name or password.")
            )
        # The validator takes up to five digits; urlsplit refuses a port
        # above 65535.
        try:
            parts.port
        except ValueError:
            raise serializers.ValidationError(_("Enter a valid port."))
        return value

    def validate(self, attrs):
        if not (
            attrs.get("offering_uuids")
            or attrs.get("backend_id")
            or attrs.get("backend_id_startswith")
        ):
            raise serializers.ValidationError(
                _(
                    "Select offerings with offering_uuids, backend_id or "
                    "backend_id_startswith."
                )
            )
        if not self.selected_offerings(attrs, attrs.get("offering_uuids")):
            raise serializers.ValidationError(
                _("No site agent offering of the service provider matches.")
            )
        return attrs


class SiteAgentConfigQuerySerializer(SiteAgentOfferingSelectionSerializer):
    """Query parameters of the service provider's site_agent_config.

    Filters, as query parameters are: an offering_uuid that names none of the
    provider's site agent offerings matches nothing. So a caller let in on
    some offerings cannot tell the provider's others from UUIDs that do not
    exist.
    """

    strict_uuids = False

    offering_uuid = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        help_text="Only these offerings; repeat the parameter for several.",
    )

    def validate(self, attrs):
        self.selected_offerings(attrs, attrs.get("offering_uuid"))
        return attrs


class SiteAgentConfigSecretSerializer(serializers.Serializer):
    """A secret the operator adds to a generated site agent configuration."""

    offering_uuid = serializers.UUIDField()
    offering_name = serializers.CharField()
    field = serializers.CharField(
        help_text="Where the secret goes in the offering, such as "
        "waldur_api_token or backend_settings.ldap.bind_password."
    )
    backend = serializers.CharField(
        allow_null=True,
        help_text="The backend that reads it; null for the offering's own fields.",
    )
    requirement = serializers.ChoiceField(
        choices=["required", "required_with_parent", "optional"],
        help_text="required_with_parent: needed once the block it sits in is set.",
    )
    in_file = serializers.BooleanField(
        help_text="Whether the file has a placeholder for it; otherwise it is "
        "only listed, to be added where it applies."
    )
    env_var = serializers.CharField(
        allow_null=True,
        help_text="The variable the placeholder names, with secret_format=env.",
    )


class SiteAgentOfferingSettingsSerializer(
    site_agent_configuration.EventSettingsSerializer,
    site_agent_configuration.AgentSettingsSerializer,
):
    """One offering of the site agent's configuration, without its secrets.

    The offering block of generate_site_agent_config, without waldur_api_url,
    waldur_api_token and waldur_offering_uuid. Event and agent settings are
    present only when set.
    """

    name = serializers.CharField()
    backend_type = serializers.CharField(
        help_text="The backend of the first role set, in role order."
    )
    order_processing_backend = serializers.CharField(required=False)
    membership_sync_backend = serializers.CharField(required=False)
    reporting_backend = serializers.CharField(required=False)
    username_management_backend = serializers.CharField(required=False)
    backend_settings = serializers.DictField(
        help_text="Settings of the backends, with their secrets left out."
    )
    backend_components = serializers.DictField(
        child=serializers.DictField(),
        help_text="The offering's components by type, as the agent reads them.",
    )
    policy_settings = serializers.DictField(
        required=False,
        help_text="The offering's SLURM periodic usage policy, if it has one.",
    )


class SiteAgentOfferingSecretSerializer(serializers.Serializer):
    """A backend secret the agent keeps in its own configuration."""

    field = serializers.CharField(
        help_text="Where the secret goes in the offering, such as "
        "backend_settings.ldap.bind_password."
    )
    backend = serializers.CharField(help_text="The backend that reads it.")
    requirement = serializers.ChoiceField(
        choices=[
            site_agent_configuration.REQUIRED,
            site_agent_configuration.REQUIRED_WITH_PARENT,
            site_agent_configuration.OPTIONAL,
        ],
        help_text="required_with_parent: needed once the block it sits in is set.",
    )


class OfferingConfigurationFindingSerializer(serializers.Serializer):
    """One finding of the site-agent consistency rules."""

    rule = serializers.ChoiceField(
        choices=consistency.RULES, help_text="The rule that found it."
    )
    severity = serializers.ChoiceField(
        choices=[consistency.ERROR, consistency.WARNING],
        help_text="error: the agent cannot work as configured, and creating an "
        "offering from a template is refused. warning: worth a look.",
    )
    field = serializers.CharField(
        help_text="Dotted path into the offering document, list items by index, "
        "such as components.0.type or agent_configuration.backend_settings."
        "cluster_name."
    )
    message = serializers.CharField()


class SiteAgentOfferingConfigSerializer(serializers.Serializer):
    """What a site agent loads for one offering."""

    offering = SiteAgentOfferingSettingsSerializer()
    secrets = SiteAgentOfferingSecretSerializer(
        many=True,
        help_text="The backend secrets the offering's backends declare; none of "
        "them is in offering.",
    )
    version = serializers.CharField(
        help_text="sha256 of offering as canonical JSON (sorted keys, no "
        "whitespace); changes when, and only when, offering does."
    )


class ProviderSiteAgentOfferingConfigSerializer(SiteAgentOfferingConfigSerializer):
    """What a site agent loads for one of the service provider's offerings."""

    offering_uuid = serializers.UUIDField()
    offering_name = serializers.CharField()
