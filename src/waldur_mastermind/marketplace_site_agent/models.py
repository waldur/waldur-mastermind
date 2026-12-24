from typing import TYPE_CHECKING

from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMIntegerField
from model_utils.models import TimeStampedModel

from waldur_core.core import models as core_models
from waldur_core.core.validators import validate_unix_path
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace_site_agent import enums

if TYPE_CHECKING:
    import datetime

    from django.db.models.fields.related_descriptors import RelatedManager


class AgentIdentity(
    core_models.UuidMixin,
    TimeStampedModel,
    core_models.NameMixin,
    core_models.SlugMixin,
):
    """Identity created for each running Waldur Site Agent."""

    if TYPE_CHECKING:
        # Annotated by delivery_health and tasks.
        last_run: datetime.datetime | None
        log_count: int

        # Reverse relations, which ty does not infer.
        agentservice_set: RelatedManager["AgentService"]

    offering = models.ForeignKey(catalog_models.Offering, on_delete=models.CASCADE)
    created_by = models.ForeignKey(
        core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    version = models.CharField(max_length=100, blank=True, null=True)
    dependencies = models.JSONField(default=list)
    config_file_path = models.CharField(
        _("Config file Path"),
        max_length=150,
        help_text=_("Example: '/etc/waldur/agent.yaml'"),
        blank=True,
        null=True,
        validators=[validate_unix_path],
    )
    config_file_content = models.TextField(blank=True, null=True)
    last_restarted = models.DateTimeField(_("Last restarted at"), default=timezone.now)
    # Pub/sub state lives on the generic EventConsumer (waldur_core.logging), not
    # on this site-agent model. A site agent owns at most one consumer.
    event_consumer = models.OneToOneField(
        "logging.EventConsumer",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agent_identity",
    )

    class Meta:
        verbose_name = _("Agent identity")
        ordering = ["created", "id"]

    def __str__(self):
        return self.name


class AgentService(core_models.UuidMixin, TimeStampedModel, core_models.NameMixin):
    """Represents a service running within an agent (event processing, usage reporting)."""

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        agentprocessor_set: RelatedManager["AgentProcessor"]

    identity = models.ForeignKey(AgentIdentity, on_delete=models.CASCADE)
    mode = models.CharField(max_length=100, blank=True, null=True)
    state = FSMIntegerField(
        choices=enums.AgentServiceState.choices,
        default=enums.AgentServiceState.ACTIVE,
    )
    statistics = models.JSONField(default=dict)

    class Meta:
        verbose_name = _("Agent service")
        ordering = ["created", "id"]
        unique_together = ("identity", "name")

    def __str__(self) -> str:
        return f"{self.identity.name} - {self.name}"


class AgentProcessor(core_models.UuidMixin, TimeStampedModel, core_models.NameMixin):
    """Represents a processor within an agent service (order processing, membership sync)."""

    service = models.ForeignKey(AgentService, on_delete=models.CASCADE)
    last_run = models.DateTimeField(
        _("Last run"), blank=True, null=True, default=timezone.now
    )
    backend_type = models.CharField(
        _("Backend type"),
        max_length=100,
        help_text=_("Type of the backend, for example SLURM."),
    )
    backend_version = models.CharField(
        _("Backend version"), max_length=100, blank=True, null=True
    )
    capabilities = models.JSONField(
        _("Capabilities"),
        default=list,
        blank=True,
        help_text=_(
            "What the processor's backend can carry out, as the agent reported "
            "it when it registered, for example release_changes."
        ),
    )

    class Meta:
        verbose_name = _("Agent processor")
        ordering = ["created", "id"]
        unique_together = ("service", "name")

    def __str__(self) -> str:
        return f"{self.service.name} - {self.name}"


class SiteAgentLog(core_models.UuidMixin, TimeStampedModel):
    """Log entry shipped from a Waldur Site Agent."""

    agent_identity = models.ForeignKey(
        AgentIdentity,
        on_delete=models.CASCADE,
        related_name="logs",
    )
    timestamp = models.FloatField(
        help_text=_("Unix timestamp of the log entry"),
        db_index=True,
    )
    level = models.CharField(
        max_length=20,
        choices=enums.LogLevel.choices,
        db_index=True,
    )
    message = models.TextField()
    module = models.CharField(max_length=255)

    class Permissions:
        customer_path = "agent_identity__offering__customer"

    class Meta:
        verbose_name = _("Site agent log")
        ordering = ["-timestamp", "id"]


class AgentConfigurationSnapshot(TimeStampedModel):
    """What Waldur served as one version of an offering's agent configuration.

    Kept so that the version an agent loaded can be compared with the one
    Waldur serves now. Only a digest is kept, never the values: role
    backends as they are (plugin names), and of every other setting, each
    component field and the policy a hash of the value. The served
    configuration holds no secret, but a plugin may keep a credential under
    a key no schema marks as one; the digest tells that it changed, not what
    it is.
    """

    offering = models.ForeignKey(
        catalog_models.Offering, on_delete=models.CASCADE, related_name="+"
    )
    version = models.CharField(max_length=64)
    digest = models.JSONField(default=dict)
    last_served = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = _("Agent configuration snapshot")
        ordering = ["created", "id"]
        unique_together = ("offering", "version")

    def __str__(self) -> str:
        return f"{self.offering_id} - {self.version}"


class AgentConfigurationReport(TimeStampedModel):
    """The configuration version a running agent process loaded.

    One per agent mode of an identity: the processes of one offering share
    the identity (order processing, usage reporting and membership sync run
    as separate processes) and each is restarted on its own.
    """

    identity = models.ForeignKey(
        AgentIdentity, on_delete=models.CASCADE, related_name="configuration_reports"
    )
    agent_mode = models.CharField(max_length=100)
    configuration_version = models.CharField(max_length=64)
    reported_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = _("Agent configuration report")
        ordering = ["agent_mode", "id"]
        unique_together = ("identity", "agent_mode")

    def __str__(self) -> str:
        return f"{self.identity} - {self.agent_mode}: {self.configuration_version}"
