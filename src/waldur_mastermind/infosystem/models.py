from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q, UniqueConstraint
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from model_utils.models import TimeStampedModel

from waldur_core.core import fields as core_fields
from waldur_core.core import models as core_models
from waldur_core.logging.mixins import LoggableMixin
from waldur_core.permissions.mixins import PermissionMixin
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    filter_queryset_for_user,
    get_connected_projects,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.resources import models as resources_models

from . import enums

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager

# An availability in percent: above 0, at most 100, up to three decimals.
AVAILABILITY_VALIDATORS = [
    MinValueValidator(Decimal("0.001")),
    MaxValueValidator(Decimal(100)),
]


def availability_field(**kwargs: Any):
    # The options pass through, so whether it is nullable is not known here.
    return models.DecimalField(  # ty: ignore[deprecated]
        max_digits=6, decimal_places=3, validators=AVAILABILITY_VALIDATORS, **kwargs
    )


class Infosystem(
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.DescribableMixin,
    LoggableMixin,
    TimeStampedModel,
):
    """A system the customer runs, as it is registered: the citizen portal,
    the tax system. It runs in one or more environments (production,
    staging, test), each with its own components, resources and protection.
    """

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        environments: RelatedManager["InfosystemEnvironment"]

    customer = models.ForeignKey(
        structure_models.Customer,
        on_delete=models.CASCADE,
        related_name="infosystems",
    )
    external_ref = models.CharField(
        max_length=255,
        blank=True,
        help_text=_("Identifier in an external register, such as RIHA."),
    )
    # The template the infosystem was started from, if any.
    template = models.ForeignKey(
        "InfosystemTemplate",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="infosystems",
    )

    class Permissions:
        customer_path = "customer"

    class Meta:
        ordering = ("name", "pk")
        constraints = [
            UniqueConstraint(
                fields=["customer", "name"],
                name="infosystem_unique_name_per_customer",
            ),
        ]

    def __str__(self):
        return self.name

    @classmethod
    def get_url_name(cls):
        return "infosystem"


class InfosystemEnvironment(
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.DescribableMixin,
    LoggableMixin,
    PermissionMixin,
    TimeStampedModel,
):
    """One environment of an infosystem (production, staging, test), made of
    components.

    It may be limited to a single project of the organisation; otherwise its
    components may come from any project of it. It has a team of its own:
    roles held on the environment reach it and nothing else of the
    organisation.
    """

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        components: RelatedManager["Component"]
        dependencies: RelatedManager["Dependency"]
        dr_policy: "DRPolicy"

    infosystem = models.ForeignKey(
        Infosystem,
        on_delete=models.CASCADE,
        related_name="environments",
    )
    kind = models.CharField(
        max_length=16,
        choices=enums.EnvironmentKinds.CHOICES,
        default=enums.EnvironmentKinds.PRODUCTION,
    )
    # The organization of the infosystem, kept here too since every
    # permission check and filter of the environment and its parts walks it.
    customer = models.ForeignKey(
        structure_models.Customer,
        on_delete=models.CASCADE,
        related_name="infosystem_environments",
    )
    # PROTECT: dropping the project must not silently widen the infosystem
    # to the whole organisation.
    # An infosystem limited to a project has nothing left once the project is
    # hard-deleted (a project's own removal is soft): it goes with it, as the
    # organization's infosystems go with the organization.
    project = models.ForeignKey(
        structure_models.Project,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="infosystem_environments",
        help_text=_("Limits the infosystem to one project of the organization."),
    )
    state = models.CharField(
        max_length=16,
        choices=enums.InfosystemStates.CHOICES,
        default=enums.InfosystemStates.DRAFT,
    )
    availability_target = availability_field(
        null=True,
        blank=True,
        help_text=_(
            "The availability the service should reach, in percent. The "
            "analysis says whether the calculated one meets it."
        ),
    )

    class Permissions:
        customer_path = "customer"
        project_path = "project"

        @staticmethod
        def build_query(user):
            # A role on any project of the organization shows its
            # infosystems too, as the infosystem list does
            # (filters.visible_to).
            return Q(
                customer__in=structure_models.Project.available_objects.filter(
                    id__in=get_connected_projects(user)
                ).values("customer_id")
            )

    class Meta:
        ordering = ("infosystem__name", "name", "pk")
        constraints = [
            UniqueConstraint(
                fields=["infosystem", "name"],
                name="infosystem_environment_unique_name",
            ),
        ]

    def __str__(self):
        return f"{self.infosystem.name} ({self.name})"

    @property
    def external_ref(self):
        return self.infosystem.external_ref

    @classmethod
    def get_permitted_objects(cls, user):
        """The infosystems whose event feed the user may read: those they
        see, as the infosystem list shows them."""
        return filter_queryset_for_user(cls.objects.all(), user)


class Component(
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.DescribableMixin,
    TimeStampedModel,
):
    """What the customer means ("the API", "the database"). Its identity
    survives the resources behind it being recreated."""

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        bindings: RelatedManager["Binding"]
        # Set by analysis.py and suggestions.py on the components they load.
        live_bindings: list["Binding"]
        candidate_resources: list[resources_models.Resource]

    environment = models.ForeignKey(
        InfosystemEnvironment, on_delete=models.CASCADE, related_name="components"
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
        catalog_models.Plan,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("The plan a planned component would be ordered on."),
    )
    # What a planned component asks for, as a template states it: the
    # function (a marketplace category), its sizing in the category's
    # components, and how many. Another offering of the category can be
    # chosen for it as long as it covers the sizing.
    category = models.ForeignKey(
        catalog_models.Category,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("The function a planned component provides."),
    )
    planned_limits = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "The limits a planned component would be ordered with, by "
            "offering component type."
        ),
    )
    planned_count = models.PositiveIntegerField(
        default=1,
        validators=[MinValueValidator(1)],
        help_text=_("How many resources a planned component would be ordered."),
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
    required_count = models.PositiveIntegerField(
        default=1,
        validators=[MinValueValidator(1)],
        help_text=_(
            "How many of its resources must be up for it to serve, such as 2 "
            "for a database of three nodes with a quorum of two."
        ),
    )
    critical = models.BooleanField(
        default=True,
        help_text=_(
            "Whether the service fails without it. One that only degrades the "
            "service does not count toward its availability."
        ),
    )
    entry_point = models.BooleanField(
        null=True,
        blank=True,
        help_text=_(
            "Whether users reach the service through it. Empty to derive it: "
            "the web components, or else those nothing depends on."
        ),
    )

    class Permissions:
        customer_path = "environment__customer"
        project_path = "environment__project"

    class Meta:
        ordering = ("environment", "name", "pk")
        constraints = [
            UniqueConstraint(
                fields=["environment", "name"],
                name="infosystem_component_unique_name",
            ),
            UniqueConstraint(
                fields=["environment", "referenced"],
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
        return f"{self.environment} / {self.name}"


def live_bindings(prefix: str = "") -> Q:
    """The bindings that stand now, through the relation ``prefix`` (such as
    ``"bindings__"``): not ended, and their resource still exists. Deleting a
    resource clears the binding's foreign key without ending it; the periodic
    re-evaluation (``bindings.sync_environment``) ends it, and until then it
    counts as live nowhere."""
    return Q(
        **{f"{prefix}unbound_at__isnull": True, f"{prefix}resource__isnull": False}
    )


class Binding(core_models.UuidMixin, models.Model):
    """One resource, or one object inside a resource, behind a component for
    a period of time. A recreated resource ends one binding and starts
    another for the same component."""

    component = models.ForeignKey(
        Component, on_delete=models.CASCADE, related_name="bindings"
    )
    resource = models.ForeignKey(
        resources_models.Resource,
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
        customer_path = "component__environment__customer"
        project_path = "component__environment__project"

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
        """As ``live_bindings`` tells."""
        return self.unbound_at is None and self.resource_id is not None


class OfferingSite(models.Model):
    """Where an offering runs: the failure domain its resources share, and
    the jurisdiction its data stays in. Offerings rarely say so themselves
    (their country is usually empty), so this is mapped once per offering."""

    offering = models.OneToOneField(
        catalog_models.Offering,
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


def provider_offering(offering):
    """The offering whose provider answers for ``offering``: its top-level
    parent. A per-tenant child offering (instances, volumes) belongs to the
    consumer's organization, but runs on its parent's cloud, so the cloud's
    provider, not the consumer, speaks for it."""
    seen = {offering.pk}
    while offering.parent_id and offering.parent_id not in seen:
        offering = offering.parent
        seen.add(offering.pk)
    return offering


class OfferingPromise(core_models.UuidMixin, TimeStampedModel):
    """The availability an offering promises for its resources. For an
    offering that defines a site (a cloud whose tenants run in it) it is also
    the site's own availability. Set by the offering's provider or staff: for
    a per-tenant child offering, the provider of its parent."""

    offering = models.OneToOneField(
        catalog_models.Offering,
        on_delete=models.CASCADE,
        related_name="infosystem_promise",
    )
    availability = availability_field(
        help_text=_("The promised availability, in percent, such as 99.95.")
    )
    source = models.CharField(
        max_length=16,
        choices=enums.PromiseSources.CHOICES,
        default=enums.PromiseSources.CONTRACT,
    )
    note = models.TextField(blank=True, default="")
    modified_by = models.ForeignKey(
        core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Permissions:
        customer_path = "offering__customer"

    class Meta:
        ordering = ("offering__name", "pk")

    def __str__(self):
        return f"{self.offering}: {self.availability}%"

    @property
    def provider(self):
        """The organization that may state and change the promise."""
        return provider_offering(self.offering).customer


class Dependency(core_models.UuidMixin, TimeStampedModel):
    """A directed edge between two components of one infosystem: the
    ``from`` component uses the ``to`` component, on a port when known.

    Edges of type depends_on give a start order, so they never form a cycle;
    that is checked when one is created, confirmed or changed (see
    ``dependencies.find_cycle``). Detected edges are suggestions until a user
    confirms them; a dismissed one is kept, so that detecting again does not
    suggest it again.
    """

    environment = models.ForeignKey(
        InfosystemEnvironment, on_delete=models.CASCADE, related_name="dependencies"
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
    unbacked_since = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_(
            "When the security-group rules stopped admitting a dependency they "
            "once admitted; empty while they do."
        ),
    )

    class Permissions:
        customer_path = "environment__customer"
        project_path = "environment__project"

    class Meta:
        ordering = ("environment", "from_component__name", "to_component__name", "pk")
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


# --- Disaster recovery (DRIM) -------------------------------------------------
#
# Waldur's side of the DRIM protocol (spec §9): the policy that protects an
# infosystem, the stores and target profiles it uses, the operations a DR
# service fetches and the events it posts back, and the packages it reports.
# By the §9.5 information boundary none of these models holds process detail:
# no log, no message, no backend fact. Design note: docs/design/drim-dr.md.


class DRStore(core_models.UuidMixin, core_models.NameMixin, TimeStampedModel):
    """An S3 bucket DRIM packages are written to."""

    customer = models.ForeignKey(
        structure_models.Customer,
        on_delete=models.CASCADE,
        related_name="dr_stores",
    )
    endpoint = models.URLField()
    bucket = models.CharField(max_length=63)
    region = models.CharField(max_length=64, blank=True, default="")
    access_key = models.CharField(max_length=255)
    secret_key = core_fields.EncryptedTextField()
    verify_ssl = models.BooleanField(default=True)
    encryption = models.CharField(
        max_length=16,
        choices=enums.DREncryption.CHOICES,
        default=enums.DREncryption.NONE,
        help_text=_("How packages are encrypted at rest; recorded in each package."),
    )
    object_lock_days = models.PositiveIntegerField(null=True, blank=True)

    class Permissions:
        customer_path = "customer"

    class Meta:
        ordering = ("customer", "name", "pk")

    def __str__(self):
        return f"{self.name} ({self.endpoint}/{self.bucket})"


class DRProfile(core_models.UuidMixin, core_models.NameMixin, TimeStampedModel):
    """A target environment a package can be restored into (spec §10), with
    the capability descriptor that says what it can honour (spec §10.5)."""

    customer = models.ForeignKey(
        structure_models.Customer,
        on_delete=models.CASCADE,
        related_name="dr_profiles",
    )
    target_offering = models.ForeignKey(
        catalog_models.Offering,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("The offering restores land on."),
    )
    target_project = models.ForeignKey(
        structure_models.Project,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("The project restores land in."),
    )
    platform = models.JSONField(
        default=dict,
        blank=True,
        help_text=_("Landing zones by name, as in the manifest's profiles."),
    )
    networks = models.JSONField(default=dict, blank=True)
    externals = models.JSONField(default=dict, blank=True)
    capability = models.JSONField(
        default=dict,
        blank=True,
        help_text=_("The target's capability descriptor (drim.capability/v1)."),
    )

    class Permissions:
        customer_path = "customer"

    class Meta:
        ordering = ("customer", "name", "pk")

    def __str__(self):
        return self.name


class DRPolicy(TimeStampedModel):
    """How an infosystem is protected."""

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        gates: RelatedManager["DRGate"]

    environment = models.OneToOneField(
        InfosystemEnvironment, on_delete=models.CASCADE, related_name="dr_policy"
    )
    # A store a policy uses cannot be deleted, unless the policy goes in the
    # same delete, as when the organization is deleted.
    store = models.ForeignKey(
        DRStore,
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="policies",
    )
    profiles = models.ManyToManyField(DRProfile, blank=True, related_name="policies")
    schedule = models.CharField(max_length=64, blank=True, default="")
    retention = models.JSONField(default=dict, blank=True)
    validate_every_seconds = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_("How often the newest package is validated; never when empty."),
    )
    rpo_seconds = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_("Recovery point objective: the newest package may be this old."),
    )
    rto_seconds = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_("Recovery time objective: how long a recovery may take."),
    )
    # The start of the RPO breach last reported, empty while none is: the
    # hourly check reports each breach once, and its end.
    rpo_breach_reported_since = models.DateTimeField(null=True, blank=True)
    consistency = models.CharField(
        max_length=16,
        choices=enums.DRConsistency.CHOICES,
        default=enums.DRConsistency.CRASH,
    )
    address_mode = models.CharField(
        max_length=16,
        choices=enums.DRAddressModes.CHOICES,
        default=enums.DRAddressModes.STATIC_REMAP,
    )
    secrets_required = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            "Names of the secrets an operator supplies on restore; never values."
        ),
    )
    application_checks = models.JSONField(
        default=list,
        blank=True,
        help_text=_("Application-level checks (level 3), in the manifest's form."),
    )
    report_key_fingerprint = models.CharField(
        max_length=128,
        blank=True,
        default="",
        help_text=_(
            "Fingerprint of the key validation reports must be signed with; "
            "any key when empty."
        ),
    )

    class Permissions:
        customer_path = "environment__customer"
        project_path = "environment__project"

    def __str__(self):
        return f"DR policy of {self.environment}"


class DROperation(core_models.UuidMixin, TimeStampedModel):
    """A command for a DR service (spec §9.2); its uuid is the taskId."""

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        events: RelatedManager["DREvent"]
        gate_runs: RelatedManager["DRGateRun"]
        validation_run: "DRValidationRun"

    environment = models.ForeignKey(
        InfosystemEnvironment, on_delete=models.CASCADE, related_name="dr_operations"
    )
    operation = models.CharField(max_length=16, choices=enums.DROperations.CHOICES)
    parameters = models.JSONField(default=dict, blank=True)
    # The manifest Waldur generated for a backup, frozen when it was enqueued.
    manifest = models.JSONField(default=dict, blank=True)
    # A recovery's gates as they were when it was requested, by manifest id:
    # what each asks for, who clears it and how long it waits. Its gate runs
    # open from these, so later changes to the gates do not reach it.
    gate_specs = models.JSONField(default=dict, blank=True)
    state = models.CharField(
        max_length=16,
        choices=enums.DRStates.CHOICES,
        default=enums.DRStates.PENDING,
    )
    stage = models.CharField(max_length=32, blank=True, default="")
    progress_percent = models.PositiveSmallIntegerField(default=0)
    last_seq = models.IntegerField(default=-1)
    reason_code = models.CharField(max_length=32, blank=True, default="")
    instructions_ref = models.CharField(max_length=255, blank=True, default="")
    requested_by = models.ForeignKey(
        core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    claimed_by = models.ForeignKey(
        core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("The DR service that fetched the operation."),
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    store = models.ForeignKey(
        DRStore,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=_(
            "The package store, as the DR policy named it when the operation "
            "was requested."
        ),
    )
    finished_at = models.DateTimeField(null=True, blank=True)

    class Permissions:
        customer_path = "environment__customer"
        project_path = "environment__project"

    class Meta:
        ordering = ("-created", "pk")

    def __str__(self):
        return f"{self.operation} of {self.environment} ({self.state})"


class DREvent(models.Model):
    """An event a DR service posted (spec §9.3), as received, or one Waldur
    wrote when it ended the operation itself (``source``)."""

    operation = models.ForeignKey(
        DROperation, on_delete=models.CASCADE, related_name="events"
    )
    seq = models.IntegerField()
    event = models.CharField(max_length=32)
    payload = models.JSONField(default=dict, blank=True)
    emitted_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(default=timezone.now)
    source = models.CharField(
        max_length=16,
        choices=enums.DREventSources.CHOICES,
        default=enums.DREventSources.SERVICE,
    )
    # Who made the portal end the operation, for an abort they asked for.
    user = models.ForeignKey(
        core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        ordering = ("operation", "seq", "pk")
        constraints = [
            UniqueConstraint(
                fields=["operation", "seq"], name="infosystem_drevent_unique_seq"
            )
        ]


class DRPackage(core_models.UuidMixin, TimeStampedModel):
    """A package revision a DR service stored, with what Waldur may know of
    it: the manifest (Waldur's own), the index and the capture provenance."""

    environment = models.ForeignKey(
        InfosystemEnvironment, on_delete=models.CASCADE, related_name="dr_packages"
    )
    operation = models.ForeignKey(
        DROperation,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="packages",
    )
    store = models.ForeignKey(
        DRStore,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="packages",
    )
    revision = models.CharField(max_length=64)
    manifest = models.JSONField(default=dict, blank=True)
    index = models.JSONField(default=dict, blank=True)
    capture = models.JSONField(default=dict, blank=True)
    size_bytes = models.BigIntegerField(default=0)
    index_checksum = models.CharField(max_length=128, blank=True, default="")
    package_format_version = models.CharField(max_length=16, blank=True, default="")
    validation_summary = models.JSONField(default=dict, blank=True)
    last_validated = models.DateTimeField(null=True, blank=True)

    class Permissions:
        customer_path = "environment__customer"
        project_path = "environment__project"

    class Meta:
        ordering = ("environment", "-created", "pk")
        constraints = [
            UniqueConstraint(
                fields=["environment", "revision"],
                name="infosystem_drpackage_unique_revision",
            )
        ]

    def __str__(self):
        return f"{self.environment} @ {self.revision}"


class DRValidationRun(core_models.UuidMixin, TimeStampedModel):
    """A validation of a package revision (DRIM §8), as the DR service
    summarized it: a verdict per run and per level, and where its signed
    report sits in the package store."""

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        levels: RelatedManager["DRValidationLevel"]

    operation = models.OneToOneField(
        DROperation, on_delete=models.CASCADE, related_name="validation_run"
    )
    environment = models.ForeignKey(
        InfosystemEnvironment,
        on_delete=models.CASCADE,
        related_name="dr_validation_runs",
    )
    package = models.ForeignKey(
        DRPackage,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="validation_runs",
    )
    revision = models.CharField(max_length=64, blank=True, default="")
    # The infosystem's runs counted from 1.
    number = models.PositiveIntegerField()
    verdict = models.CharField(
        max_length=16, choices=enums.DRValidationVerdicts.CHOICES
    )
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    executed = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("How many checks ran.")
    )
    clone_seconds = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_("How long the restored copy existed, teardown included."),
    )
    torn_down = models.BooleanField(
        null=True, blank=True, help_text=_("Whether the restored copy was removed.")
    )
    report_path = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=_("The signed report's path in the package store."),
    )
    report_sha256 = models.CharField(max_length=64, blank=True, default="")
    signature_algorithm = models.CharField(max_length=32, blank=True, default="")
    public_key_fingerprint = models.CharField(max_length=128, blank=True, default="")
    reason_code = models.CharField(
        max_length=32,
        blank=True,
        default="",
        help_text=_(
            "Why the operation ended without a summary, when it did: its reason code."
        ),
    )

    class Permissions:
        customer_path = "environment__customer"
        project_path = "environment__project"

    class Meta:
        ordering = ("environment", "-number", "pk")
        constraints = [
            UniqueConstraint(
                fields=["environment", "number"],
                name="infosystem_drvalidationrun_unique_number",
            )
        ]

    def __str__(self):
        return f"Validation {self.number} of {self.environment} ({self.verdict})"


class DRValidationLevel(models.Model):
    """One check level of a validation run, with the verdicts of its checks
    and nothing else of them (§9.5)."""

    run = models.ForeignKey(
        DRValidationRun, on_delete=models.CASCADE, related_name="levels"
    )
    level = models.CharField(max_length=16, choices=enums.DRValidationLevels.CHOICES)
    # The level's place in DRIM §8.1, to list them in the order they run.
    position = models.PositiveSmallIntegerField(default=0)
    verdict = models.CharField(max_length=16, choices=enums.DRCheckVerdicts.CHOICES)
    seconds = models.PositiveIntegerField(null=True, blank=True)
    checks = models.JSONField(
        default=list,
        blank=True,
        help_text=_("The level's checks: name, verdict and the mode achieved."),
    )

    class Meta:
        ordering = ("run", "position", "pk")
        constraints = [
            UniqueConstraint(
                fields=["run", "level"], name="infosystem_drvalidationlevel_unique"
            )
        ]

    def __str__(self):
        return f"{self.level}: {self.verdict}"


class DRStatusLink(core_models.UuidMixin, TimeStampedModel):
    """A link that shows anyone holding it the infosystem's protection
    status, read-only, until it expires or is revoked. Only the token's hash
    is kept."""

    environment = models.ForeignKey(
        InfosystemEnvironment, on_delete=models.CASCADE, related_name="dr_status_links"
    )
    token_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(
        core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=_("Who the link was given to, for the people managing it."),
    )

    class Permissions:
        customer_path = "environment__customer"
        project_path = "environment__project"

    class Meta:
        ordering = ("-created", "pk")

    def __str__(self):
        return f"Status link of {self.environment}"

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None and self.expires_at > timezone.now()


# A gate waits a day for people unless it says otherwise.
DEFAULT_GATE_TIMEOUT_SECONDS = 86400


class DRGate(core_models.UuidMixin, TimeStampedModel):
    """A point where a recovery, a validation or a failback stops for
    people: approvals, the custodians of secrets, or a manual step. The DR
    service pauses there in WAITING_INPUT and resumes once the portal says
    the gate is cleared."""

    policy = models.ForeignKey(DRPolicy, on_delete=models.CASCADE, related_name="gates")
    operation = models.CharField(
        max_length=16,
        choices=enums.DRGateOperations.CHOICES,
        default=enums.DRGateOperations.RECOVER,
        help_text=_("The operation the gate stops."),
    )
    position = models.CharField(
        max_length=32,
        choices=enums.DRGatePositions.CHOICES,
        default=enums.DRGatePositions.BEFORE_HANDOVER,
    )
    level = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text=_("Before-level: the boot level the gate stops before, from 2."),
    )
    # A disabled gate is kept with its settings but stops nothing: it is
    # left out of the manifest and of the operations requested meanwhile.
    is_enabled = models.BooleanField(default=True)
    # The gate's place among the gates of the policy; gates at the same
    # position are passed in this order.
    order = models.PositiveIntegerField(default=0)
    kind = models.CharField(max_length=16, choices=enums.DRGateKinds.CHOICES)
    title = models.CharField(max_length=255)
    instructions = models.TextField(
        blank=True, default="", help_text=_("Shown while the recovery waits; Markdown.")
    )
    approvals_required = models.PositiveSmallIntegerField(
        default=2, help_text=_("Approval: how many distinct approvers.")
    )
    secret_names = models.JSONField(
        default=list,
        blank=True,
        help_text=_("Secret: names from the policy's secrets; never values."),
    )
    confirmations_required = models.PositiveSmallIntegerField(
        default=1,
        help_text=_("Secret: how many distinct custodians confirm each secret."),
    )
    owner_role = models.CharField(
        max_length=150,
        blank=True,
        default="",
        help_text=_(
            "Manual: the role whose holders complete the step; the "
            "infosystem's managers when empty."
        ),
    )
    timeout_seconds = models.PositiveIntegerField(default=DEFAULT_GATE_TIMEOUT_SECONDS)

    class Permissions:
        customer_path = "policy__environment__customer"
        project_path = "policy__environment__project"

    class Meta:
        ordering = ("policy", "order", "created", "pk")

    def __str__(self):
        return f"{self.title} ({self.kind}, {self.operation} {self.position})"


class DRGateRun(core_models.UuidMixin, TimeStampedModel):
    """A recovery waiting at a gate: opened when the DR service reports
    WAITING_INPUT pointing at the gate, with what the gate asked for then."""

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        actions: RelatedManager["DRGateAction"]

    operation = models.ForeignKey(
        DROperation, on_delete=models.CASCADE, related_name="gate_runs"
    )
    gate = models.ForeignKey(
        DRGate, on_delete=models.SET_NULL, null=True, blank=True, related_name="runs"
    )
    # The gate's id in the manifest the operation carries.
    gate_ref = models.CharField(max_length=64)
    # The gate as it was when the recovery reached it: kind, title, position,
    # instructions and what clears it. Changing the gate later changes
    # nothing for this run.
    spec = models.JSONField(default=dict, blank=True)
    state = models.CharField(
        max_length=16,
        choices=enums.DRGateRunStates.CHOICES,
        default=enums.DRGateRunStates.PENDING,
    )
    opened_at = models.DateTimeField(default=timezone.now)
    deadline = models.DateTimeField()
    cleared_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("operation", "opened_at", "pk")
        constraints = [
            UniqueConstraint(
                fields=["operation", "gate_ref"], name="infosystem_drgaterun_unique"
            )
        ]

    def __str__(self):
        return f"{self.spec.get('title', self.gate_ref)} of {self.operation} ({self.state})"


class DRGateAction(models.Model):
    """Who approved, confirmed a secret or completed a step at a gate, and
    when. A confirmation names the secret, never its value."""

    run = models.ForeignKey(DRGateRun, on_delete=models.CASCADE, related_name="actions")
    user = models.ForeignKey(
        core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # Kept with the action: the record says who it was after the account goes.
    user_name = models.CharField(max_length=255, blank=True, default="")
    kind = models.CharField(max_length=16, choices=enums.DRGateActionKinds.CHOICES)
    secret_name = models.CharField(max_length=255, blank=True, default="")
    comment = models.TextField(blank=True, default="")
    created = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("run", "created", "pk")
        constraints = [
            UniqueConstraint(
                fields=["run", "user", "kind", "secret_name"],
                name="infosystem_drgateaction_distinct_people",
            )
        ]

    def __str__(self):
        return f"{self.user_name} {self.kind} {self.secret_name}".strip()


class InfosystemTemplate(
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.DescribableMixin,
    TimeStampedModel,
):
    """A typical infosystem, curated by staff: the functions it is made of,
    how they depend on each other and how big each is. It names no
    offering: an environment started from it picks, for each function, one
    of the offerings of its category that covers the sizing."""

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        components: RelatedManager["TemplateComponent"]

    state = models.CharField(
        max_length=16,
        choices=enums.TemplateStates.CHOICES,
        default=enums.TemplateStates.DRAFT,
    )
    version = models.PositiveIntegerField(default=1)
    # Set for the templates shipped with the code, which the loader updates.
    key = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        ordering = ("name", "pk")
        constraints = [
            UniqueConstraint(
                fields=["key"],
                condition=~Q(key=""),
                name="infosystem_template_unique_key",
            ),
        ]

    def __str__(self):
        return self.name

    @classmethod
    def get_url_name(cls):
        return "infosystem-template"


class TemplateComponent(
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.DescribableMixin,
):
    """A function of a template: a marketplace category, its sizing in the
    category's components and how many of it."""

    template = models.ForeignKey(
        InfosystemTemplate, on_delete=models.CASCADE, related_name="components"
    )
    role = models.CharField(
        max_length=32,
        choices=enums.ComponentRoles.CHOICES,
        default=enums.ComponentRoles.OTHER,
    )
    category = models.ForeignKey(
        catalog_models.Category,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    # Narrows the category to one kind of offering (an offering type such as
    # OpenStack.Instance), where the category holds several.
    offering_type = models.CharField(max_length=100, blank=True, default="")
    # Amounts by category component type, in the category component's unit.
    sizing = models.JSONField(default=dict, blank=True)
    count = models.PositiveIntegerField(default=1, validators=[MinValueValidator(1)])
    required_count = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1)]
    )
    critical = models.BooleanField(default=True)
    entry_point = models.BooleanField(null=True, blank=True)

    class Meta:
        ordering = ("template", "pk")
        constraints = [
            UniqueConstraint(
                fields=["template", "name"],
                name="infosystem_template_component_unique_name",
            ),
        ]

    def __str__(self):
        return f"{self.template} / {self.name}"


class TemplateDependency(core_models.UuidMixin):
    template = models.ForeignKey(
        InfosystemTemplate, on_delete=models.CASCADE, related_name="dependencies"
    )
    from_component = models.ForeignKey(
        TemplateComponent, on_delete=models.CASCADE, related_name="+"
    )
    to_component = models.ForeignKey(
        TemplateComponent, on_delete=models.CASCADE, related_name="+"
    )
    type = models.CharField(
        max_length=16,
        choices=enums.DependencyTypes.CHOICES,
        default=enums.DependencyTypes.DEPENDS_ON,
    )
    port = models.PositiveIntegerField(null=True, blank=True)
    protocol = models.CharField(max_length=16, blank=True, default="")

    class Meta:
        ordering = ("template", "pk")
