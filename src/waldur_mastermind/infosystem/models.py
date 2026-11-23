from django.db import models
from django.db.models import Q, UniqueConstraint
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from model_utils.models import TimeStampedModel

from waldur_core.core import models as core_models
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import models as marketplace_models

from . import enums


class Infosystem(
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.DescribableMixin,
    TimeStampedModel,
):
    """A system the customer runs, made of components.

    An organisation owns any number of infosystems. One may be limited to a
    single project; otherwise its components may come from any project of the
    organisation.
    """

    customer = models.ForeignKey(
        structure_models.Customer,
        on_delete=models.CASCADE,
        related_name="infosystems",
    )
    # PROTECT: dropping the project must not silently widen the infosystem
    # to the whole organisation.
    project = models.ForeignKey(
        structure_models.Project,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="infosystems",
        help_text=_("Limits the infosystem to one project of the organization."),
    )
    external_ref = models.CharField(
        max_length=255,
        blank=True,
        help_text=_("Identifier in an external register, such as RIHA."),
    )
    state = models.CharField(
        max_length=16,
        choices=enums.InfosystemStates.CHOICES,
        default=enums.InfosystemStates.DRAFT,
    )

    class Permissions:
        customer_path = "customer"
        project_path = "project"

    class Meta:
        ordering = ("name", "pk")

    def __str__(self):
        return self.name


class Component(
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.DescribableMixin,
    TimeStampedModel,
):
    """What the customer means ("the API", "the database"). Its identity
    survives the resources behind it being recreated."""

    infosystem = models.ForeignKey(
        Infosystem, on_delete=models.CASCADE, related_name="components"
    )
    role = models.CharField(
        max_length=32,
        choices=enums.ComponentRoles.CHOICES,
        default=enums.ComponentRoles.OTHER,
    )
    kind = models.CharField(
        max_length=16,
        choices=enums.ComponentKinds.CHOICES,
        default=enums.ComponentKinds.BOUND,
    )
    selector = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            'How resources are found: {"type": "resource", "offering_uuid", '
            '"offering_type", "plan_uuid", "project_uuid", "name_glob"} or '
            '{"type": "manual"}.'
        ),
    )
    expected_min = models.PositiveIntegerField(null=True, blank=True)
    expected_max = models.PositiveIntegerField(null=True, blank=True)
    intended_plan = models.ForeignKey(
        marketplace_models.Plan,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("The plan a planned component would be ordered on."),
    )
    declared = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Values stated for an external component, such as availability, "
            "RTO, RPO and jurisdiction."
        ),
    )
    # SET_NULL: the owner may be deleted; the reference stays, broken, so
    # that the referencing infosystem is told what it lost.
    referenced = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="references",
        help_text=_(
            "For a reference: the component of another infosystem of the "
            "organization that it uses. Empty when that component was deleted."
        ),
    )

    class Permissions:
        customer_path = "infosystem__customer"
        project_path = "infosystem__project"

    class Meta:
        ordering = ("infosystem", "name", "pk")
        constraints = [
            UniqueConstraint(
                fields=["infosystem", "name"],
                name="infosystem_component_unique_name",
            ),
            UniqueConstraint(
                fields=["infosystem", "referenced"],
                condition=Q(referenced__isnull=False),
                name="infosystem_component_unique_reference",
            ),
        ]

    @property
    def is_reference(self) -> bool:
        return self.kind == enums.ComponentKinds.REFERENCE

    @property
    def is_broken(self) -> bool:
        """A reference whose owner component was deleted."""
        return self.is_reference and self.referenced_id is None

    def __str__(self):
        return f"{self.infosystem} / {self.name}"


class Binding(core_models.UuidMixin, models.Model):
    """One resource, or one object inside a resource, behind a component for
    a period of time. A recreated resource ends one binding and starts
    another for the same component."""

    component = models.ForeignKey(
        Component, on_delete=models.CASCADE, related_name="bindings"
    )
    resource = models.ForeignKey(
        marketplace_models.Resource,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # Kept when the resource row is gone, so the history still names it.
    resource_uuid = models.CharField(max_length=32, blank=True)
    resource_name = models.CharField(max_length=255, blank=True)
    # An object inside the resource, such as a Kubernetes workload, which may
    # have no row of its own in Waldur.
    scope_kind = models.CharField(max_length=64, blank=True)
    scope_name = models.CharField(max_length=255, blank=True)
    origin = models.CharField(
        max_length=16,
        choices=enums.BindingOrigins.CHOICES,
        default=enums.BindingOrigins.SELECTOR,
    )
    bound_at = models.DateTimeField(default=timezone.now)
    unbound_at = models.DateTimeField(null=True, blank=True)
    unbind_reason = models.CharField(max_length=255, blank=True)

    class Permissions:
        customer_path = "component__infosystem__customer"
        project_path = "component__infosystem__project"

    class Meta:
        ordering = ("-bound_at", "pk")
        constraints = [
            # One live binding per resource and object inside it, so two
            # components (of the same or another infosystem) never claim it.
            UniqueConstraint(
                fields=["resource", "scope_kind", "scope_name"],
                condition=Q(unbound_at__isnull=True),
                name="infosystem_binding_one_live_per_scope",
            )
        ]

    def __str__(self):
        target = self.resource_name or self.resource_uuid
        if self.scope_name:
            target = f"{target} / {self.scope_kind}/{self.scope_name}"
        return f"{self.component}: {target}"

    @property
    def is_live(self):
        return self.unbound_at is None


class OfferingSite(models.Model):
    """Where an offering runs: the failure domain its resources share, and
    the jurisdiction its data stays in. Offerings rarely say so themselves
    (their country is usually empty), so this is mapped once per offering."""

    offering = models.OneToOneField(
        marketplace_models.Offering,
        on_delete=models.CASCADE,
        related_name="infosystem_site",
    )
    site = models.CharField(
        max_length=64, help_text=_("Site or data center, such as EE02.")
    )
    jurisdiction = models.CharField(
        max_length=8,
        blank=True,
        help_text=_("Country or region code where data stays, such as EE or EU."),
    )

    def __str__(self):
        return f"{self.offering}: {self.site}"


class Dependency(core_models.UuidMixin, TimeStampedModel):
    """A directed edge between two components of one infosystem: the
    ``from`` component uses the ``to`` component, on a port when known.

    Edges of type depends_on give a start order, so they never form a cycle;
    that is checked when one is created, confirmed or changed (see
    ``dependencies.find_cycle``). Detected edges are suggestions until a user
    confirms them; a dismissed one is kept, so that detecting again does not
    suggest it again.
    """

    infosystem = models.ForeignKey(
        Infosystem, on_delete=models.CASCADE, related_name="dependencies"
    )
    from_component = models.ForeignKey(
        Component, on_delete=models.CASCADE, related_name="dependencies_out"
    )
    to_component = models.ForeignKey(
        Component, on_delete=models.CASCADE, related_name="dependencies_in"
    )
    type = models.CharField(
        max_length=16,
        choices=enums.DependencyTypes.CHOICES,
        default=enums.DependencyTypes.DEPENDS_ON,
    )
    criticality = models.CharField(
        max_length=8,
        choices=enums.DependencyCriticalities.CHOICES,
        default=enums.DependencyCriticalities.HARD,
    )
    port = models.PositiveIntegerField(null=True, blank=True)
    protocol = models.CharField(max_length=16, null=True, blank=True)
    origin = models.CharField(
        max_length=16,
        choices=enums.DependencyOrigins.CHOICES,
        default=enums.DependencyOrigins.USER,
    )
    confirmed = models.BooleanField(default=False)
    dismissed = models.BooleanField(
        default=False,
        help_text=_(
            "A detected dependency the user rejected. Kept so that detecting "
            "again does not suggest it again."
        ),
    )
    detail = models.JSONField(
        default=dict,
        blank=True,
        help_text=_("Where a detected dependency comes from, such as the rules."),
    )

    class Permissions:
        customer_path = "infosystem__customer"
        project_path = "infosystem__project"

    class Meta:
        ordering = ("infosystem", "from_component__name", "to_component__name", "pk")
        constraints = [
            UniqueConstraint(
                fields=["from_component", "to_component", "port"],
                nulls_distinct=False,
                name="infosystem_dependency_unique_edge",
            ),
            models.CheckConstraint(
                condition=~Q(from_component=models.F("to_component")),
                name="infosystem_dependency_no_self_edge",
            ),
        ]

    def __str__(self):
        port = f":{self.port}" if self.port else ""
        return f"{self.from_component.name} → {self.to_component.name}{port}"
