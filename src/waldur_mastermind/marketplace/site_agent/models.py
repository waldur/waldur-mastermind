import logging

from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMField, FSMIntegerField, transition
from model_utils.models import TimeStampedModel

from waldur_core.core import models as core_models
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import get_scope_ids
from waldur_core.structure import models as structure_models
from waldur_mastermind.common import mixins as common_mixins

logger = logging.getLogger(__name__)


class IntegrationStatus(core_models.UuidMixin):
    """
    Backend integration status tracking.

    Tracks integration status with different agent types and connection
    monitoring. Provides visibility into backend service health and
    connectivity status.
    """

    class States:
        UNKNOWN = 1
        ACTIVE = 2
        DISCONNECTED = 3

        CHOICES = (
            (UNKNOWN, "Unknown"),
            (ACTIVE, "Active"),
            (DISCONNECTED, "Disconnected"),
        )

    class AgentTypes:
        ORDER_PROCESSING = 1
        USAGE_REPORTING = 2
        GLAUTH_SYNC = 3
        RESOURCE_SYNC = 4
        EVENT_PROCESSING = 5

        CHOICES = (
            (ORDER_PROCESSING, "Order processing"),
            (USAGE_REPORTING, "Usage reporting"),
            (GLAUTH_SYNC, "Glauth sync"),
            (RESOURCE_SYNC, "Resource sync"),
            (EVENT_PROCESSING, "Event processing"),
        )

    agent_type = models.CharField(
        max_length=20, choices=AgentTypes.CHOICES, default=AgentTypes.ORDER_PROCESSING
    )
    offering = models.ForeignKey(
        "marketplace.Offering",
        on_delete=models.CASCADE,
    )
    status = FSMIntegerField(default=States.UNKNOWN, choices=States.CHOICES)
    last_request_timestamp = models.DateTimeField(
        _("time of latest backend request"), null=True, blank=True, editable=False
    )
    service_name = models.CharField(_("Service name"), max_length=150, default="")

    class Meta:
        app_label = "marketplace"
        ordering = ["id"]
        unique_together = ("offering", "agent_type")

    @transition(
        field=status,
        source="*",
        target=States.ACTIVE,
    )
    def set_backend_active(self):
        pass

    @transition(
        field=status,
        source=States.ACTIVE,
        target=States.DISCONNECTED,
    )
    def set_backend_disconnected(self):
        pass

    def set_last_request_timestamp(self):
        self.last_request_timestamp = timezone.now()


def filter_by_backend_resource_permission(user):
    """Rows whose offering the user may manage backend resources for.

    Mirrors the detail check, permission_factory(MANAGE_OFFERING_BACKEND_RESOURCES,
    ["offering", "offering.customer"]): roles are matched on the permission itself,
    as has_permission does. Staff and global support never reach this query, since
    filter_queryset_for_user returns every row to them. Support can therefore list
    rows whose detail check refuses them, as on any model scoped by GenericRoleFilter.
    """
    permission = PermissionEnum.MANAGE_OFFERING_BACKEND_RESOURCES
    customer_ids = get_scope_ids(
        user,
        ContentType.objects.get_for_model(structure_models.Customer),
        permission=permission,
    )
    from waldur_mastermind.marketplace.catalog.models import Offering

    offering_ids = get_scope_ids(
        user, ContentType.objects.get_for_model(Offering), permission=permission
    )
    return Q(offering__customer__in=customer_ids) | Q(offering__in=offering_ids)


class BackendResource(
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.BackendMixin,
    TimeStampedModel,
    common_mixins.BackendMetadataMixin,
):
    """
    Backend resource representation for import capabilities.

    Represents resources in external backends that can be imported
    into the marketplace. Provides metadata and identification for
    backend resource discovery and import processes.
    """

    """This model represents a resource in backend, which could be imported."""

    offering = models.ForeignKey(to="marketplace.Offering", on_delete=models.CASCADE)
    project = models.ForeignKey(to=structure_models.Project, on_delete=models.CASCADE)

    class Permissions:
        build_query = filter_by_backend_resource_permission

    class Meta:
        app_label = "marketplace"


class BackendResourceRequest(
    core_models.UuidMixin, TimeStampedModel, core_models.ErrorMessageMixin
):
    """
    Backend resource request processing.

    Manages backend resource requests with state management and
    timing tracking. Provides request lifecycle management for
    backend operations and resource processing.
    """

    class States:
        SENT = "Sent"
        PROCESSING = "Processing"
        DONE = "Done"
        ERRED = "Erred"

        CHOICES = (
            (SENT, SENT),
            (PROCESSING, PROCESSING),
            (DONE, DONE),
            (ERRED, ERRED),
        )

    started = models.DateTimeField(
        blank=True, null=True, help_text=_("Time when request processing started")
    )
    finished = models.DateTimeField(
        blank=True, null=True, help_text=_("Time when request processing finished")
    )

    state = FSMField(choices=States.CHOICES, default=States.SENT)
    offering = models.ForeignKey(to="marketplace.Offering", on_delete=models.CASCADE)

    @transition(field=state, source=States.SENT, target=States.PROCESSING)
    def start_processing(self):
        self.started = timezone.now()

    @transition(field=state, source=States.PROCESSING, target=States.DONE)
    def set_done(self):
        self.finished = timezone.now()

    @transition(field=state, source="*", target=States.ERRED)
    def set_erred(self):
        self.finished = timezone.now()

    class Permissions:
        build_query = filter_by_backend_resource_permission

    class Meta:
        app_label = "marketplace"
