from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from waldur_core.core import access, auth_utils, contributions
from waldur_core.logging import enums as logging_enums
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import has_permission
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    SITE_AGENT_COMPATIBLE_OFFERING_TYPES,
)
from waldur_mastermind.marketplace.plugin_options import serializer_from_options
from waldur_mastermind.marketplace.site_agent import agent_configuration, queries
from waldur_mastermind.marketplace_site_agent import (
    config_drift,
    delivery_health,
    enums,
    models,
)
from waldur_mastermind.marketplace_site_agent.options import AgentPluginOptions
from waldur_mastermind.marketplace_site_agent.utils import (
    AGENT_CONFIG_VISIBILITY,
    can_manage_offering_agent,
    can_see_agent_config,
)


class AgentProcessorSerializer(serializers.HyperlinkedModelSerializer):
    service = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.AgentService.objects.all(),
    )
    service_name = serializers.CharField(source="service.name", read_only=True)

    class Meta:
        model = models.AgentProcessor
        fields = (
            "uuid",
            "url",
            "service",
            "service_name",
            "name",
            "last_run",
            "backend_type",
            "backend_version",
            "capabilities",
            "created",
            "modified",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-site-agent-processor-detail",
            },
        }


class NestedAgentProcessorSerializer(AgentProcessorSerializer):
    class Meta:
        model = models.AgentProcessor
        fields = (
            "uuid",
            "url",
            "name",
            "last_run",
            "backend_type",
            "backend_version",
            "capabilities",
            "created",
            "modified",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-site-agent-processor-detail",
            },
        }


class AgentProcessorCreateSerializer(serializers.ModelSerializer):
    # Reported on every registration: an agent that leaves it out, such as one
    # older than the field, reports no capabilities.
    capabilities = serializers.ListField(
        child=serializers.CharField(max_length=100), required=False, default=list
    )

    class Meta:
        model = models.AgentProcessor
        fields = ("name", "backend_type", "backend_version", "capabilities")


class AgentServiceSerializer(serializers.HyperlinkedModelSerializer):
    identity = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.AgentIdentity.objects.all(),
    )
    identity_name = serializers.CharField(source="identity.name", read_only=True)
    state = serializers.SerializerMethodField()
    processors = NestedAgentProcessorSerializer(
        many=True, read_only=True, source="agentprocessor_set"
    )

    class Meta:
        model = models.AgentService
        fields = (
            "uuid",
            "url",
            "identity",
            "identity_name",
            "name",
            "mode",
            "state",
            "statistics",
            "created",
            "modified",
            "processors",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-site-agent-service-detail",
            },
        }

    @extend_schema_field(
        serializers.ChoiceField(choices=enums.AgentServiceState.VALUES)
    )
    def get_state(self, service: models.AgentService) -> str:
        return service.get_state_display()


class NestedAgentServiceSerializer(AgentServiceSerializer):
    class Meta:
        model = models.AgentService
        fields = (
            "uuid",
            "url",
            "name",
            "mode",
            "state",
            "statistics",
            "created",
            "modified",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-site-agent-service-detail",
            },
        }


class AgentServiceCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.AgentService
        fields = ("name", "mode")


class AgentServiceStatisticsSerializer(serializers.Serializer):
    statistics = serializers.JSONField(
        help_text="Statistics data to be stored for the service"
    )


class AgentDependencySerializer(serializers.Serializer):
    package = serializers.CharField()
    version = serializers.CharField()


class AgentCompatibilitySerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["unknown", "incompatible", "compatible"])
    minimum_required = serializers.CharField(required=False)
    message = serializers.CharField()


def unique_dependencies(dependencies):
    """The dependencies in their order, each package and version once.

    An agent reports one entry per plugin entry point, so a package that
    registers several backends would otherwise be listed several times.
    """
    seen = set()
    result = []
    for dependency in dependencies or []:
        key = (dependency.get("package"), dependency.get("version"))
        if key not in seen:
            seen.add(key)
            result.append(dependency)
    return result


class AgentIdentitySerializer(serializers.HyperlinkedModelSerializer):
    offering = serializers.SlugRelatedField(
        slug_field="uuid",
        # The queryset is deliberately unfiltered: a type whitelist here would
        # make an existing offering of an unsupported type report as "does not
        # exist". The type is checked in validate_offering instead.
        queryset=catalog_models.Offering.objects.all(),
        help_text="UUID of an offering with a site-agent compatible type.",
    )
    offering_name = serializers.CharField(source="offering.name", read_only=True)
    created_by = serializers.SlugRelatedField(
        slug_field="uuid",
        read_only=True,
        allow_null=True,
    )
    services = NestedAgentServiceSerializer(
        many=True, read_only=True, source="agentservice_set"
    )
    dependencies = AgentDependencySerializer(many=True, required=False)

    def validate_offering(self, value):
        # Rights first, type second: the field queryset spans every offering, so
        # reporting an unsupported type to a caller who cannot manage the
        # offering would tell them it exists and what type it is — for offerings
        # they cannot otherwise see, drafts and private ones included.
        request = self.context.get("request")
        if request is not None and not can_manage_offering_agent(request, value):
            raise PermissionDenied()
        if value.type not in SITE_AGENT_COMPATIBLE_OFFERING_TYPES:
            raise serializers.ValidationError(
                f"Offering type {value.type} is not supported by site agents."
            )
        # An agent identity's offering is fixed at creation. The field's queryset
        # is not scoped to the caller, and update (PUT) only gates on managing
        # the CURRENT offering — so allowing a change would let an offering
        # manager repoint the record onto an offering they don't control. A PUT
        # that re-sends the same offering (a full round-trip) is still fine.
        if self.instance is not None and value != self.instance.offering:
            raise serializers.ValidationError(
                "Offering cannot be changed after the agent identity is created."
            )
        return value

    compatibility = serializers.SerializerMethodField()

    class Meta:
        model = models.AgentIdentity
        fields = (
            "uuid",
            "url",
            "offering",
            "offering_name",
            "created_by",
            "name",
            "version",
            "dependencies",
            "config_file_path",
            "config_file_content",
            "last_restarted",
            "created",
            "modified",
            "services",
            "compatibility",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-site-agent-identity-detail",
            },
            "config_file_content": {"help_text": AGENT_CONFIG_VISIBILITY},
        }

    def validate_dependencies(self, value):
        return unique_dependencies(value)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Identities registered before duplicates were dropped on write still
        # hold them.
        if "dependencies" in data:
            data["dependencies"] = unique_dependencies(data["dependencies"])
        # Decided per identity, as secret_options is per offering: one page
        # mixes identities of offerings the caller may and may not change.
        if "config_file_content" in data and not self._can_see_config(instance):
            del data["config_file_content"]
        return data

    def _can_see_config(self, agent_identity) -> bool:
        request = self.context.get("request")
        if request is None:
            return False
        # Who may change the offering is decided once per offering; whether an
        # identity manager created the identity, per identity.
        return contributions.RenderContext(self.context).memo(
            (
                "site_agent.config_visible",
                agent_identity.offering_id,
                agent_identity.created_by_id,
            ),
            lambda: can_see_agent_config(request, agent_identity),
        )

    @extend_schema_field(AgentCompatibilitySerializer)
    def get_compatibility(self, agent):
        from packaging.version import InvalidVersion, Version

        from waldur_mastermind.marketplace_site_agent.contracts import (
            MINIMUM_SITE_AGENT_VERSION,
        )

        if not agent.version:
            return {"status": "unknown", "message": "Agent version not reported"}

        try:
            agent_version = Version(agent.version)
            min_version = Version(MINIMUM_SITE_AGENT_VERSION)
        except InvalidVersion:
            return {
                "status": "unknown",
                "message": f"Cannot parse version '{agent.version}'",
            }

        if agent_version < min_version:
            return {
                "status": "incompatible",
                "minimum_required": MINIMUM_SITE_AGENT_VERSION,
                "message": f"Agent v{agent.version} is below minimum v{MINIMUM_SITE_AGENT_VERSION} "
                "for current STOMP message contracts. Some messages may fail to process.",
            }

        return {
            "status": "compatible",
            "minimum_required": MINIMUM_SITE_AGENT_VERSION,
            "message": "Agent is compatible with current message contracts.",
        }


class AgentEventSubscriptionCreateSerializer(serializers.Serializer):
    observable_object_type = serializers.ChoiceField(
        choices=[
            (member.value, member.value)
            for member in logging_enums.ObservableObjectType
        ],
        help_text="The type of object to observe for events",
    )
    description = serializers.CharField(
        max_length=500,
        required=False,
        help_text="Optional description for the event subscription",
    )


class AgentQueueRegistrationSerializer(serializers.Serializer):
    # No `description` field: unlike the legacy EventSubscription, EventConsumer
    # has nowhere to store it and register_queue never read it — exposing it in
    # the schema implied a persistence that never happened.
    object_types = serializers.ListField(
        child=serializers.ChoiceField(
            choices=[
                (member.value, member.value)
                for member in logging_enums.ObservableObjectType
            ],
        ),
        required=False,
        # No default: an omitted field means "keep the current filter", an
        # explicit [] means "all types". With default=list an agent that simply
        # stopped sending the field on restart would silently widen its queue
        # from a narrow set back to the full firehose.
        help_text=(
            "List of observable object types to receive. An explicit empty list "
            "means all types; omitting the field leaves the current filter "
            "unchanged."
        ),
    )


class AgentQueueRegistrationResponseSerializer(serializers.Serializer):
    rmq_username = serializers.CharField(
        help_text="RabbitMQ username (UUID hex) for STOMP authentication",
    )
    queue_name = serializers.CharField(
        help_text="RabbitMQ queue name (consumer_{consumer_uuid})",
    )
    vhost = serializers.CharField(
        help_text="RabbitMQ virtual host (user UUID)",
    )
    observable_object_types = serializers.ListField(
        child=serializers.CharField(),
        help_text="List of observable object types routed to this queue",
    )


class CleanupRequestSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField(
        default=True,
        help_text="If true, only return what would be deleted without actually deleting",
    )
    older_than_hours = serializers.IntegerField(
        default=24,
        min_value=1,
        help_text="Delete entries older than this many hours",
    )


class CleanupResponseItemSerializer(serializers.Serializer):
    uuid = serializers.UUIDField()
    name = serializers.CharField()
    offering__name = serializers.CharField(required=False)
    created = serializers.DateTimeField(required=False)
    identity__name = serializers.CharField(required=False)
    state = serializers.CharField(required=False)
    modified = serializers.DateTimeField(required=False)


class CleanupResponseSerializer(serializers.Serializer):
    deleted_count = serializers.IntegerField(
        help_text="Number of items deleted (or would be deleted in dry run)"
    )
    dry_run = serializers.BooleanField(help_text="Whether this was a dry run")
    items = CleanupResponseItemSerializer(
        many=True,
        help_text="List of deleted (or to-be-deleted) items",
    )


class AgentStatsOfferingCountSerializer(serializers.Serializer):
    offering__name = serializers.CharField()
    offering__uuid = serializers.UUIDField()
    count = serializers.IntegerField()


class AgentStatsIdentitiesSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    by_offering = AgentStatsOfferingCountSerializer(many=True)


class AgentStatsServicesStateSerializer(serializers.Serializer):
    active = serializers.IntegerField()
    idle = serializers.IntegerField()
    error = serializers.IntegerField()


class AgentStatsServicesSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    by_state = AgentStatsServicesStateSerializer()
    stale_count = serializers.IntegerField()


class AgentStatsBackendTypeSerializer(serializers.Serializer):
    backend_type = serializers.CharField(allow_null=True)
    count = serializers.IntegerField()


class AgentStatsProcessorsSerializer(serializers.Serializer):
    total = serializers.IntegerField()
    by_backend_type = AgentStatsBackendTypeSerializer(many=True)
    stale_count = serializers.IntegerField()


class AgentStatsResponseSerializer(serializers.Serializer):
    identities = AgentStatsIdentitiesSerializer(
        help_text="Statistics about agent identities"
    )
    services = AgentStatsServicesSerializer(help_text="Statistics about agent services")
    processors = AgentStatsProcessorsSerializer(
        help_text="Statistics about agent processors"
    )


class ActiveAgentTaskSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    args = serializers.ListField(child=serializers.CharField(), required=False)
    worker = serializers.CharField()


class ScheduledAgentTaskSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    eta = serializers.CharField()


class ReservedAgentTaskSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()


class AgentTaskStatsResponseSerializer(serializers.Serializer):
    active_tasks = ActiveAgentTaskSerializer(
        many=True,
        help_text="Currently running agent-related tasks",
    )
    scheduled_tasks = ScheduledAgentTaskSerializer(
        many=True,
        help_text="Scheduled agent-related tasks",
    )
    reserved_tasks = ReservedAgentTaskSerializer(
        many=True,
        help_text="Reserved agent-related tasks",
    )
    error = serializers.CharField(
        required=False,
        help_text="Error message if task inspection failed",
    )


# Agent Connection Stats Serializers (Part B)


class AgentRmqConnectionSerializer(serializers.Serializer):
    """Serializer for RabbitMQ connection status of an agent subscription."""

    connected = serializers.BooleanField(
        read_only=True,
        allow_null=True,
        help_text="Whether the agent has an active connection; null when "
        "unknown because RabbitMQ keeps no statistics and lists no connections",
    )
    source_ip = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Client IP address of active connection",
    )
    connected_at = serializers.DateTimeField(
        read_only=True,
        allow_null=True,
        help_text="Connection establishment timestamp",
    )
    state = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Connection state: 'running', 'blocked', 'blocking'",
    )
    recv_oct = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Bytes received on this connection",
    )
    send_oct = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Bytes sent on this connection",
    )


class AgentEventSubscriptionWithConnectionSerializer(serializers.Serializer):
    """Serializer for event subscription with RabbitMQ connection status."""

    uuid = serializers.UUIDField(
        read_only=True,
        help_text="Event subscription UUID",
    )
    created = serializers.DateTimeField(
        read_only=True,
        help_text="When the subscription was created",
    )
    observable_objects = serializers.JSONField(
        read_only=True,
        help_text="List of observable object configurations",
    )
    rmq_connection = AgentRmqConnectionSerializer(
        read_only=True,
        allow_null=True,
        help_text="RabbitMQ connection status for this subscription",
    )


class AgentQueueInfoSerializer(serializers.Serializer):
    """Serializer for RabbitMQ queue information."""

    name = serializers.CharField(
        read_only=True,
        help_text="Queue name",
    )
    messages = serializers.IntegerField(
        read_only=True,
        help_text="Number of messages in queue",
    )
    consumers = serializers.IntegerField(
        read_only=True,
        allow_null=True,
        help_text="Number of active consumers; null when unknown because "
        "RabbitMQ keeps no statistics (management_agent."
        "disable_metrics_collector, on in the official rabbitmq image)",
    )
    object_type = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Parsed object type from queue name",
    )
    kind = serializers.ChoiceField(
        choices=logging_enums.QueueKind.choices(),
        read_only=True,
        help_text="Whether this is the agent's unified consumer queue or a "
        "legacy subscription queue",
    )


class AgentServiceStatusSerializer(serializers.Serializer):
    """Serializer for agent service status in connection stats."""

    uuid = serializers.UUIDField(
        read_only=True,
        help_text="Service UUID",
    )
    name = serializers.CharField(
        read_only=True,
        help_text="Service name",
    )
    state = serializers.CharField(
        read_only=True,
        help_text="Service state: ACTIVE, IDLE, or ERROR",
    )
    modified = serializers.DateTimeField(
        read_only=True,
        help_text="Last modification timestamp",
    )


class AgentConnectionInfoSerializer(serializers.Serializer):
    """Serializer for individual agent connection status."""

    uuid = serializers.UUIDField(
        read_only=True,
        help_text="Agent identity UUID",
    )
    name = serializers.CharField(
        read_only=True,
        help_text="Agent name",
    )
    offering_uuid = serializers.UUIDField(
        read_only=True,
        help_text="Associated offering UUID",
    )
    offering_name = serializers.CharField(
        read_only=True,
        help_text="Associated offering name",
    )
    version = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Agent version",
    )
    last_restarted = serializers.DateTimeField(
        read_only=True,
        help_text="When the agent was last restarted",
    )
    connected = serializers.BooleanField(
        read_only=True,
        allow_null=True,
        help_text="Whether the agent is connected to RabbitMQ: a consumer reads "
        "its queue or a legacy subscription has a connection. Null when unknown: "
        "RabbitMQ keeps no statistics (management_agent.disable_metrics_collector, "
        "on in the official rabbitmq image), so queues carry no consumer count "
        "and no connection is listed",
    )
    event_consumer_uuid = serializers.UUIDField(
        read_only=True,
        allow_null=True,
        help_text="UUID of the unified event consumer the agent drains, "
        "null while it still runs on legacy subscriptions",
    )
    # Who the queue runs as, and on what credential. Blank/null for an agent
    # still on legacy subscriptions, and for consumers registered before the
    # attribution was recorded.
    user_uuid = serializers.UUIDField(
        read_only=True, allow_null=True, help_text="Consumer owner UUID"
    )
    user_username = serializers.CharField(
        read_only=True, allow_null=True, help_text="Consumer owner username"
    )
    user_full_name = serializers.CharField(
        read_only=True, allow_null=True, help_text="Consumer owner full name"
    )
    user_is_staff = serializers.BooleanField(
        read_only=True,
        allow_null=True,
        help_text="Whether the consumer owner is a staff user, whose delivery "
        "scope is platform-wide",
    )
    auth_kind = serializers.ChoiceField(
        choices=auth_utils.auth_method_choices(include_blank=True),
        read_only=True,
        allow_null=True,
        help_text="How the agent authenticated when it registered the queue",
    )
    auth_token_prefix = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Prefix of the Personal Access Token backing the queue",
    )
    auth_token_name = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Name of the Personal Access Token backing the queue",
    )
    authorized_via = serializers.ChoiceField(
        choices=logging_enums.ConsumerAuthorization.choices(include_blank=True),
        read_only=True,
        allow_null=True,
        help_text="Permission branch that authorized the registration",
    )
    delivery_blocked_reason = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Why no event can reach this consumer, null when delivery works",
    )
    services = AgentServiceStatusSerializer(
        many=True,
        read_only=True,
        help_text="Services running within this agent",
    )
    event_subscriptions = AgentEventSubscriptionWithConnectionSerializer(
        many=True,
        read_only=True,
        help_text="Event subscriptions with connection status",
    )
    queues = AgentQueueInfoSerializer(
        many=True,
        read_only=True,
        help_text="RabbitMQ queues for this agent's offering",
    )


class AgentConnectionSummarySerializer(serializers.Serializer):
    """Serializer for agent connection stats summary."""

    total_agents = serializers.IntegerField(
        read_only=True,
        help_text="Total number of registered agents",
    )
    connected_agents = serializers.IntegerField(
        read_only=True,
        help_text="Number of agents with active RMQ connections",
    )
    disconnected_agents = serializers.IntegerField(
        read_only=True,
        help_text="Number of agents known to have no active connection",
    )
    unknown_agents = serializers.IntegerField(
        read_only=True,
        help_text="Number of agents whose connection state is unknown because "
        "RabbitMQ keeps no statistics; counted in neither connected_agents nor "
        "disconnected_agents",
    )
    consumer_stats_available = serializers.BooleanField(
        read_only=True,
        help_text="False when RabbitMQ lists queues without a consumer count "
        "(management_agent.disable_metrics_collector, on in the official "
        "rabbitmq image): consumer counts and connection states are then "
        "unknown, not zero",
    )
    total_queued_messages = serializers.IntegerField(
        read_only=True,
        help_text="Total messages across all agent queues",
    )


class AgentConnectionStatsResponseSerializer(serializers.Serializer):
    """Response serializer for agent connection statistics."""

    agents = AgentConnectionInfoSerializer(
        many=True,
        read_only=True,
        help_text="List of agents with connection status",
    )
    summary = AgentConnectionSummarySerializer(
        read_only=True,
        help_text="Summary statistics",
    )


# What validate_agent_identity_uuid lets through, for the API schema. Change
# the two together.
PUSHES_AGENT_LOGS = access.custom(
    "Staff, or who holds OFFERING.CREATE on the organization of, or "
    "OFFERING.UPDATE on, the offering of every agent identity the entries name."
)


class SiteAgentLogCreateSerializer(serializers.Serializer):
    """Input: one log entry. The agent sends a list of these."""

    agent_identity_uuid = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.AgentIdentity.objects.filter(
            offering__type__in=SITE_AGENT_COMPATIBLE_OFFERING_TYPES
        ),
    )
    timestamp = serializers.FloatField()
    level = serializers.ChoiceField(choices=enums.LogLevel.CHOICES)
    message = serializers.CharField()
    module = serializers.CharField(max_length=255)

    def validate_agent_identity_uuid(self, agent_identity):
        request = self.context.get("request")
        if request:
            checked = contributions.RenderContext(self.context).memo(
                "site_agent.checked_identity_pks", set
            )
            if agent_identity.pk not in checked:
                offering = agent_identity.offering
                can_push = has_permission(
                    request, PermissionEnum.CREATE_OFFERING, offering.customer
                ) or has_permission(request, PermissionEnum.UPDATE_OFFERING, offering)
                if not can_push:
                    raise PermissionDenied()
                checked.add(agent_identity.pk)
        return agent_identity


class SiteAgentLogSerializer(serializers.ModelSerializer):
    offering_uuid = serializers.UUIDField(
        source="agent_identity.offering.uuid", read_only=True
    )
    offering = serializers.HyperlinkedRelatedField(
        source="agent_identity.offering",
        view_name="marketplace-provider-offering-detail",
        read_only=True,
        lookup_field="uuid",
    )
    agent_identity_uuid = serializers.UUIDField(
        source="agent_identity.uuid",
        read_only=True,
    )

    class Meta:
        model = models.SiteAgentLog
        fields = (
            "uuid",
            "offering",
            "offering_uuid",
            "agent_identity_uuid",
            "timestamp",
            "level",
            "message",
            "module",
            "created",
        )


class AgentPluginSerializer(serializers.Serializer):
    """One backend of the site agent plugin catalogue."""

    name = serializers.CharField(
        help_text="Entry point name, as used in the agent configuration"
    )
    package = serializers.CharField()
    version = serializers.CharField(
        help_text="Version of the package the catalog was built from"
    )
    roles = serializers.ListField(
        child=serializers.ChoiceField(choices=agent_configuration.ROLES)
    )
    settings_schema = serializers.JSONField(
        allow_null=True, help_text="JSON Schema of the backend settings"
    )
    component_schema = serializers.JSONField(
        allow_null=True, help_text="JSON Schema of the plugin's component fields"
    )
    secret_settings = serializers.ListField(
        child=serializers.CharField(),
        help_text="Dotted paths of settings that stay in the agent configuration file",
    )


class AgentConfigurationReportRequestSerializer(serializers.Serializer):
    """The configuration version an agent process loaded at start."""

    agent_mode = serializers.ChoiceField(
        choices=config_drift.AGENT_MODES,
        help_text="The agent process that loaded it. Each is kept on its own, "
        "as each is restarted on its own.",
    )
    configuration_version = serializers.RegexField(
        r"^[0-9a-f]{64}$",
        help_text="The version site_agent_config served when the agent loaded it.",
    )


class AgentConfigurationDriftItemSerializer(serializers.Serializer):
    """One part of an agent configuration that changed. Never a value."""

    section = serializers.ChoiceField(
        choices=config_drift.SECTIONS,
        help_text="offering: the offering's own fields (name). role: an agent "
        "role's backend. setting: an event or agent setting. backend_setting: "
        "a backend setting, nested keys dotted. component: a component, with "
        "the fields that changed. policy: the periodic usage policy.",
    )
    key = serializers.CharField()
    change = serializers.ChoiceField(choices=config_drift.CHANGE_KINDS)
    fields = serializers.ListField(
        child=serializers.CharField(),
        help_text="Of a changed component, the fields that changed.",
    )
    old_backend = serializers.CharField(
        allow_null=True, help_text="Of a role, the backend the agent runs."
    )
    new_backend = serializers.CharField(
        allow_null=True, help_text="Of a role, the backend Waldur serves now."
    )


class AgentConfigurationStatusSerializer(serializers.Serializer):
    """Whether an agent process runs the configuration Waldur serves."""

    agent_mode = serializers.CharField()
    loaded_version = serializers.CharField(
        help_text="The version the agent process loaded at start."
    )
    current_version = serializers.CharField(
        help_text="The version site_agent_config serves now."
    )
    reported_at = serializers.DateTimeField(
        help_text="When the agent process last reported; one that stopped "
        "running stops reporting."
    )
    restart_needed = serializers.BooleanField(
        help_text="The agent runs another version than Waldur serves. It keeps "
        "it until restarted."
    )
    changes_known = serializers.BooleanField(
        help_text="Whether Waldur still holds the loaded version, so that "
        "changes lists what changed; false for a version it no longer keeps."
    )
    changes = AgentConfigurationDriftItemSerializer(many=True)


AgentPluginOptionsSerializer = serializer_from_options(
    AgentPluginOptions,
    "AgentPluginOptionsSerializer",
    module=__name__,
)


class DeliveryHealthQuerySerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(required=False)
    problem = serializers.ChoiceField(choices=queries.PROBLEM_CHOICES, required=False)


class AgentHealthSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()
    version = serializers.CharField(allow_blank=True)
    last_run = serializers.DateTimeField(allow_null=True)
    problems = serializers.ListField(
        child=serializers.ChoiceField(choices=delivery_health.AGENT_PROBLEM_CHOICES)
    )


class ResourceSyncProgressSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=enums.ResourceSyncStatuses.choices)
    total = serializers.IntegerField(help_text="Resources kept in sync.")
    synced = serializers.IntegerField(
        help_text="Resources synced, or created, within the last two hours."
    )
    synced_last_hour = serializers.IntegerField(
        help_text="Resources the site agent synced within the last hour."
    )
    unconfirmed = serializers.IntegerField(
        help_text="Resources the site agent was asked to sync and has not confirmed yet."
    )
    due = serializers.IntegerField(
        help_text="Resources the next periodic runs will ask about."
    )
    last_requested_at = serializers.DateTimeField(allow_null=True)
    last_synced_at = serializers.DateTimeField(allow_null=True)


class OfferingDeliveryHealthSerializer(serializers.Serializer):
    offering_uuid = serializers.CharField(source="offering.uuid.hex")
    offering_name = serializers.CharField(source="offering.name")
    customer_name = serializers.CharField(source="offering.customer.name")
    flags_not_applied = serializers.IntegerField(
        help_text="Resources whose reported QoS disagrees with paused or downscaled."
    )
    never_confirmed = serializers.IntegerField(
        help_text="Resources asked to sync again whose last sync is over a day old."
    )
    not_verifiable = serializers.IntegerField(
        help_text=(
            "Paused or downscaled resources whose QoS the offering does not "
            "set, so whether it was applied cannot be told."
        )
    )
    agents = AgentHealthSerializer(many=True)
    has_problems = serializers.BooleanField()
    takes_resource_messages = serializers.BooleanField(
        help_text=(
            "Whether a site agent of the offering is on a queue that resource "
            "messages reach, so that a pull of one of its resources is heard."
        )
    )
    takes_sync_requests = serializers.BooleanField(
        help_text=(
            "Whether a site agent of the offering receives requests to "
            "synchronize all of its resources."
        )
    )
    sync = ResourceSyncProgressSerializer(
        help_text="Progress of the periodic sync of the offering's resources."
    )


class DeliveryAffectedResourceSerializer(serializers.Serializer):
    resource_uuid = serializers.CharField()
    resource_name = serializers.CharField()
    backend_id = serializers.CharField(allow_blank=True)
    project_uuid = serializers.CharField()
    project_name = serializers.CharField()
    customer_uuid = serializers.CharField()
    customer_name = serializers.CharField()
    offering_uuid = serializers.CharField()
    offering_name = serializers.CharField()
    problem = serializers.ChoiceField(choices=queries.PROBLEM_CHOICES)
    reason = serializers.CharField()
    last_sync = serializers.DateTimeField()
