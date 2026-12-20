from collections.abc import Callable, Iterable, Mapping
from datetime import timedelta
from decimal import Decimal
from typing import Any, Literal, cast

from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.validators import (
    MaxValueValidator,
    MinValueValidator,
    RegexValidator,
)
from django.db import models
from django.db.models import Index, Prefetch, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMIntegerField, transition
from model_utils import FieldTracker
from model_utils.models import TimeStampedModel
from model_utils.tracker import FieldInstanceTracker
from netfields import CidrAddressField, NetManager

import waldur_core.media.mixins
from waldur_core.configuration import config as constance_config
from waldur_core.core import fields as core_fields
from waldur_core.core import mixins as core_mixins
from waldur_core.core import models as core_models
from waldur_core.core import utils as core_utils
from waldur_core.core import validators as core_validators
from waldur_core.logging.mixins import LoggableMixin
from waldur_core.media.downscale import DEFAULT_HERO_MAX_SIZE
from waldur_core.media.mixins import get_upload_path
from waldur_core.media.validators import ImageValidator
from waldur_core.permissions.mixins import PermissionMixin
from waldur_core.permissions.utils import get_users
from waldur_core.quotas import fields as quotas_fields
from waldur_core.quotas import models as quotas_models
from waldur_core.structure import models as structure_models
from waldur_core.structure.mixins import CoordinatesMixin
from waldur_mastermind.common import formula as common_formula
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.marketplace import billing_mode, managers, plugins
from waldur_mastermind.marketplace.attribute_types import ATTRIBUTE_TYPES
from waldur_mastermind.marketplace.catalog import offering_resources
from waldur_mastermind.marketplace.catalog.plugin_options import ProviderAccountOptions
from waldur_mastermind.marketplace.enums import (
    MAX_LIMIT_DECIMAL_PLACES,
    AccountScopes,
    AccountSettingSources,
    BillingModes,
    BillingTypes,
    CategoryColumnWidget,
    DiscountAggregations,
    LimitPeriods,
    OfferingReleaseStatuses,
    OfferingStates,
)
from waldur_mastermind.marketplace.pricing import periods as pricing_periods
from waldur_mastermind.marketplace.secret_options import SecretOptionsField


def _order_target_models():
    # Order lives in marketplace.orders, which imports this module.
    return [apps.get_model("marketplace", "Order")]


class ServiceProvider(
    PermissionMixin,
    core_models.UuidMixin,
    core_models.DescribableMixin,
    waldur_core.media.mixins.ImageModelMixin,
    TimeStampedModel,
):
    """
    Service provider model representing organizations that offer services.

    Represents organizations that provide services in the marketplace.
    Includes notification settings, API credentials, and lead contact
    information for order processing.
    """

    customer = models.OneToOneField(structure_models.Customer, on_delete=models.CASCADE)
    enable_notifications = models.BooleanField(default=True)
    show_supplier_details = models.BooleanField(
        default=False,
        help_text=_(
            "Show the provider organization's contact details (name, address, "
            "phone, email, VAT and registration numbers, contact details) to "
            "every signed-in user who can see its offerings."
        ),
    )
    api_secret_code = models.CharField(max_length=255, null=True, blank=True)
    lead_email = models.EmailField(
        null=True,
        blank=True,
        help_text=_(
            "Email for notification about new request based orders. "
            "If this field is set, notifications will be sent."
        ),
    )
    lead_subject = models.CharField(
        max_length=255,
        blank=True,
        help_text=_(
            "Notification subject template. Django template variables can be used."
        ),
    )
    lead_body = models.TextField(
        blank=True,
        help_text=_(
            "Notification body template. Django template variables can be used."
        ),
        validators=[core_validators.validate_template_syntax],
    )
    allowed_domains = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            "List of allowed domains for offering endpoints. "
            "Only staff can modify this field. "
        ),
    )
    # Account settings for the provider's offerings, under the same keys and
    # validated by the same serializer (AccountOptionsSerializer) as an
    # offering's plugin options. An offering's own value wins, then the value
    # here, then the built-in default -- exactly as PosixIdPool.resolve() picks a
    # pool, one mental model for operators who configure both on the same
    # provider. An absent key means the provider does not set it.
    account_options = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Account settings for this provider's offerings: account_scope, "
            "username_generation_policy, username_anonymized_prefix, "
            "homedir_prefix and login_shell. Each applies to every offering "
            "that does not set the plugin option of the same name. "
            "project_groups_enabled is the provider's own: it gives every "
            "project using the provider's services one POSIX group."
        ),
    )

    # A change to the username settings regenerates the usernames of the
    # offerings that inherit them.
    tracker = cast(FieldInstanceTracker, FieldTracker(fields=["account_options"]))

    @property
    def account_scope(self) -> str:
        """The provider's own account scope; per offering when it sets none."""
        return (
            ProviderAccountOptions.from_dict(self.account_options).account_scope
            or AccountScopes.OFFERING
        )

    @property
    def project_groups_enabled(self) -> bool:
        """Whether the provider gets one POSIX group per project using it."""
        return ProviderAccountOptions.from_dict(
            self.account_options
        ).project_groups_enabled

    class Permissions:
        customer_path = "customer"

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Service provider")

    def __str__(self):
        return str(self.customer)

    @classmethod
    def get_url_name(cls):
        return "marketplace-service-provider"

    @property
    def has_active_offerings(self) -> bool:
        # Exclude auto-created infrastructure child offerings (e.g. OpenStack.Instance/Volume)
        # which have a parent set and are not part of the provider's marketplace catalogue.
        return (
            Offering.objects.filter(customer=self.customer, parent__isnull=True)
            .exclude(state=OfferingStates.ARCHIVED)
            .exists()
        )

    @property
    def offering_count(self) -> int:
        return (
            Offering.objects.filter(
                customer=self.customer,
                state__in=[
                    OfferingStates.ACTIVE,
                    OfferingStates.PAUSED,
                    OfferingStates.UNAVAILABLE,
                ],
            )
            # Catalog entries for a cloud's tenants, not offerings of their own.
            .exclude_aggregates()
            .count()
        )

    def generate_api_secret_code(self):
        # The code is the HS256 key for signed public API calls. RFC 7518
        # wants at least 256 bits of key; 48 chars of pwgen's 54-symbol
        # alphabet give ~276 bits, and PyJWT warns on keys under 32 bytes.
        self.api_secret_code = core_utils.pwgen(48)

    def save(self, *args, **kwargs):
        if not self.pk:
            self.generate_api_secret_code()
        super().save(*args, **kwargs)


class CategoryGroup(
    core_models.UuidMixin,
    TimeStampedModel,
):
    """
    Organizational grouping for categories.

    Provides hierarchical organization of marketplace categories
    with title, icon, and description. Used to group related
    categories for better navigation and organization.
    """

    title = models.CharField(blank=False, max_length=255)
    icon = models.FileField(
        upload_to="marketplace_category_group_icons",
        blank=True,
        null=True,
        validators=[ImageValidator],
    )
    description = models.TextField(blank=True)

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Category group")
        verbose_name_plural = _("Category groups")
        ordering = ["title", "id"]

    def __str__(self):
        return str(self.title)

    @classmethod
    def get_url_name(cls):
        return "marketplace-category-group"


class OfferingGroup(
    core_models.UuidMixin,
    core_models.DescribableMixin,
    TimeStampedModel,
):
    """
    Logical grouping of related offerings within a single service provider.

    Used to express that several offerings belong to the same backend
    entity (e.g. a SLURM cluster whose partitions are exposed as separate
    offerings). All offerings in a group must share the same customer.
    """

    title = models.CharField(blank=False, max_length=255)
    icon = models.FileField(
        upload_to="marketplace_offering_group_icons",
        blank=True,
        null=True,
        validators=[ImageValidator],
    )
    customer = models.ForeignKey(
        on_delete=models.CASCADE,
        to=structure_models.Customer,
        related_name="offering_groups",
    )

    class Permissions:
        customer_path = "customer"

        @staticmethod
        def build_query(user):
            # A service provider manager holds their role on the
            # ServiceProvider, which customer_path does not reach.
            return Q(
                customer__serviceprovider__in=managers.get_connected_serviceproviders(
                    user
                )
            )

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Offering group")
        verbose_name_plural = _("Offering groups")
        ordering = ["title", "id"]

    def __str__(self):
        return str(self.title)

    @classmethod
    def get_url_name(cls):
        return "marketplace-offering-group"


class Category(
    core_models.BackendMixin,
    core_models.UuidMixin,
    quotas_models.QuotaModelMixin,
    TimeStampedModel,
):
    """
    Main category model for marketplace offerings.

    Provides categorization for marketplace offerings with quota management,
    default flags for VM/volume/tenant categories, and backend integration.
    Supports offering organization and filtering in the marketplace.
    """

    id: int
    columns: models.Manager["CategoryColumn"]
    sections: models.Manager["Section"]
    components: models.Manager["CategoryComponent"]
    offerings: models.Manager["Offering"]
    articles: models.Manager["CategoryHelpArticle"]

    title = models.CharField(blank=False, max_length=255)
    icon = models.FileField(
        upload_to="marketplace_category_icons",
        blank=True,
        null=True,
        validators=[ImageValidator],
    )
    description = models.TextField(blank=True)

    default_vm_category = models.BooleanField(
        default=False,
        help_text=_(
            'Set to "true" if this category is for OpenStack VM. Only one category can have "true" value.'
        ),
    )
    default_volume_category = models.BooleanField(
        default=False,
        help_text=_(
            'Set to true if this category is for OpenStack Volume. Only one category can have "true" value.'
        ),
    )
    group = models.ForeignKey(
        CategoryGroup, blank=True, null=True, on_delete=models.SET_NULL
    )

    def clean_fields(self, exclude=None):
        super().clean_fields(exclude=exclude)

        for flag in [
            "default_volume_category",
            "default_vm_category",
        ]:
            if getattr(self, flag):
                category = (
                    Category.objects.filter(**{flag: True}).exclude(id=self.id).first()
                )
                if category:
                    raise ValidationError(
                        {
                            flag: _("%s is already %s.")
                            % (category, flag.replace("_", " ")),
                        }
                    )

    class Quotas(quotas_models.QuotaModelMixin.Quotas):
        offering_count = quotas_fields.QuotaField(is_backend=True)

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Category")
        verbose_name_plural = _("Categories")
        ordering = ["title", "id"]

    def __str__(self):
        return str(self.title)

    @classmethod
    def get_url_name(cls):
        return "marketplace-category"


class CategoryColumn(
    core_models.UuidMixin,
):
    """
    Configuration model for rendering resource tables with custom columns.

    Defines custom columns for resource tables with attribute mapping
    and widget support for UI customization. Allows filtering and
    sorting by resource attributes.
    """

    """
    This model is needed in order to render resources table with extra columns.
    Usually each column corresponds to specific resource attribute.
    However, one table column may correspond to several resource attributes.
    In this case custom widget should be specified.
    If attribute field is specified, it is possible to filter and sort resources by it's value.
    """

    class Meta:
        app_label = "marketplace"
        ordering = ["category", "index", "id"]

    category = models.ForeignKey(
        on_delete=models.CASCADE, to=Category, related_name="columns"
    )
    index = models.PositiveSmallIntegerField(
        help_text=_("Index allows to reorder columns.")
    )
    title = models.CharField(
        blank=False, max_length=255, help_text=_("Title is rendered as column header.")
    )
    attribute = models.CharField(
        blank=True,
        max_length=255,
        help_text=_("Resource attribute is rendered as table cell."),
    )
    widget = models.CharField(
        blank=True,
        null=True,
        max_length=255,
        help_text=_("Widget field allows to customize table cell rendering."),
        choices=CategoryColumnWidget.CHOICES,
    )

    def __str__(self):
        return str(self.title)

    def clean(self):
        if not self.attribute and not self.widget:
            raise ValidationError(
                _("Either attribute or widget field should be specified.")
            )


class Section(TimeStampedModel):
    """
    Organizational section within categories containing related attributes.

    Groups related attributes within a category with support for
    standalone tab rendering. Used for organizing complex attribute
    sets in the marketplace UI.
    """

    attributes: models.Manager["Attribute"]

    key = models.CharField(primary_key=True, max_length=255)
    title = models.CharField(blank=False, max_length=255)
    category = models.ForeignKey(
        on_delete=models.CASCADE, to=Category, related_name="sections"
    )
    is_standalone = models.BooleanField(
        default=False, help_text=_("Whether section is rendered as a separate tab.")
    )

    def __str__(self):
        return str(self.title)

    class Meta:
        app_label = "marketplace"


InternalNameValidator = RegexValidator(
    r"^[a-zA-Z0-9_\-\/:]+$",
    message="Internal name must contain only alphanumeric characters, underscores, hyphens, and slashes.",
)


class Attribute(TimeStampedModel, core_models.UuidMixin):
    """
    Configuration model for category attributes.

    Defines attributes with types, validation rules, and default values.
    Supports various attribute types for dynamic form generation in
    the marketplace interface.
    """

    options: models.Manager["AttributeOption"]

    key = models.CharField(
        primary_key=True, max_length=255, validators=[InternalNameValidator]
    )
    title = models.CharField(blank=False, max_length=255)
    section = models.ForeignKey(
        on_delete=models.CASCADE, to=Section, related_name="attributes"
    )
    type = models.CharField(max_length=255, choices=ATTRIBUTE_TYPES)
    required = models.BooleanField(
        default=False, help_text=_("A value must be provided for the attribute.")
    )
    default = models.JSONField(null=True, blank=True)

    def __str__(self):
        return str(self.title)

    class Meta:
        app_label = "marketplace"


class AttributeOption(core_models.UuidMixin, models.Model):
    """
    Options for choice-based attributes.

    Provides key-value pairs for dropdown selections in choice-based
    attributes. Used to define available options for attribute selection.
    """

    attribute = models.ForeignKey(
        Attribute, related_name="options", on_delete=models.CASCADE
    )
    key = models.CharField(max_length=255, validators=[InternalNameValidator])
    title = models.CharField(max_length=255)

    class Meta:
        app_label = "marketplace"
        unique_together = ("attribute", "key")

    def __str__(self):
        return str(self.title)


class BaseComponent(LoggableMixin, core_models.DescribableMixin):
    """
    Abstract base class for measured units.

    Provides common functionality for measured units with name, type,
    and measurement unit fields. Used for billing and usage tracking
    across different component types.
    """

    class Meta:
        abstract = True

    name = models.CharField(
        max_length=150,
        help_text=_("Display name for the measured unit, for example, Floating IP."),
    )
    type = models.CharField(
        max_length=50,
        help_text=_(
            "Unique internal name of the measured unit, for example floating_ip."
        ),
        validators=[InternalNameValidator],
    )
    measured_unit = models.CharField(
        max_length=30, help_text=_("Unit of measurement, for example, GB."), blank=True
    )

    def get_log_fields(self):
        return (
            "name",
            "type",
            "measured_unit",
        )


class CategoryComponent(BaseComponent, core_models.UuidMixin):
    """
    Category-level component definition.

    Defines components at the category level with unique type constraint
    per category. Used as a template for offering components and provides
    base component definitions for categories.
    """

    class Meta:
        app_label = "marketplace"
        unique_together = ("type", "category")

    category = models.ForeignKey(
        on_delete=models.CASCADE, to=Category, related_name="components"
    )

    def __str__(self):
        return f"{self.name}, category: {self.category.title}"


def offering_has_plans(offering):
    """
    Validator function checking if offering has associated plans.

    Checks if the offering has plans directly or inherits plans from its parent.
    Used as a condition for offering state transitions.

    Args:
        offering: Offering instance to check

    Returns:
        bool: True if offering has plans, False otherwise
    """
    return offering.plans.count() or (offering.parent and offering.parent.plans.count())


class OfferingProfile(
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.DescribableMixin,
    TimeStampedModel,
):
    """Logical grouping of offerings that share a common user-role catalog.

    A profile defines a curated set of Roles (e.g. "Cluster Admin",
    "Namespace Manager" for a Rancher-cluster profile). Offerings opt in by
    setting their `profile` FK. The profile's roles are reconciled onto
    every bound offering as RoleAvailability rows. Adding/removing roles
    on the profile triggers async reconciliation across all bound offerings.

    Profile catalog (the role set itself) is curated by staff via
    OfferingProfileViewSet. Binding an offering to one of those profiles
    is a per-offering operation: anyone with UPDATE_OFFERING on that
    offering's customer (service-provider owner / staff) can attach or
    detach. Distinct from Offering.type (the plugin id) — a Rancher
    cluster delivered via site-agent and one delivered via the native
    plugin can share the same profile.
    """

    roles = models.ManyToManyField(
        "permissions.Role",
        related_name="offering_profiles",
        blank=True,
        help_text=_(
            "Role catalog. These roles become assignable on every offering "
            "bound to this profile."
        ),
    )

    class Meta:
        app_label = "marketplace"
        ordering = ["name", "id"]


class Offering(
    core_models.BackendMixin,
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.SlugMixin,
    core_models.DescribableMixin,
    quotas_models.QuotaModelMixin,
    PermissionMixin,
    TimeStampedModel,
    core_mixins.ScopeMixin,
    LoggableMixin,
    core_mixins.DataciteMixin,
    CoordinatesMixin,
    waldur_core.media.mixins.ImageModelMixin,
    common_mixins.BackendMetadataMixin,
):
    """
    Central marketplace offering model.

    Provides comprehensive functionality for marketplace offerings including
    state management, pricing, attributes, and integration with external systems.
    Supports different offering types, billing models, and access control.
    """

    children: models.Manager["Offering"]
    components: models.Manager["OfferingComponent"]
    plans: models.Manager["Plan"]
    screenshots: models.Manager["Screenshot"]
    files: models.Manager["OfferingFile"]
    endpoints: models.Manager["OfferingAccessEndpoint"]
    user_consents: models.Manager["UserOfferingConsent"]
    terms_of_service_configs: models.Manager["OfferingTermsOfService"]
    get_state_display: Callable[
        [], Literal["Draft", "Active", "Paused", "Archived", "Unavailable"]
    ]

    class States(OfferingStates):
        pass

    # Displayed as a full-width hero cover image on offering/resource detail views.
    MAX_IMAGE_SIZE = DEFAULT_HERO_MAX_SIZE

    thumbnail = models.FileField(
        upload_to="marketplace_service_offering_thumbnails",
        blank=True,
        null=True,
        validators=[ImageValidator],
    )
    remote_image_uuid = models.UUIDField(null=True, blank=True, default=None)
    full_description = models.TextField(blank=True)
    vendor_details = models.TextField(blank=True)
    getting_started = models.TextField(blank=True)
    integration_guide = models.TextField(blank=True)
    category = models.ForeignKey(
        on_delete=models.CASCADE, to=Category, related_name="offerings"
    )
    compliance_checklist = models.ForeignKey(
        to="checklist.Checklist",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="offerings",
        limit_choices_to={"checklist_type": "offering_compliance"},
        help_text=_("Checklist that offering users must complete for compliance"),
    )
    offering_group = models.ForeignKey(
        to=OfferingGroup,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="offerings",
        help_text=_(
            "Logical group this offering belongs to. Group must share the same customer."
        ),
    )
    customer = models.ForeignKey(
        on_delete=models.CASCADE,
        to=structure_models.Customer,
        related_name="+",
        null=True,
    )
    project = models.ForeignKey(
        on_delete=models.CASCADE,
        to=structure_models.Project,
        related_name="+",
        null=True,
        blank=True,
    )
    # Volume offering is linked with VPC offering via parent field
    parent = models.ForeignKey["Offering"](
        on_delete=models.CASCADE,
        to="Offering",
        null=True,
        blank=True,
        related_name="children",
    )
    attributes = models.JSONField(
        blank=True, default=dict, help_text=_("Fields describing Category.")
    )
    options = models.JSONField(
        blank=True,
        default=dict,
        help_text=_("Fields describing resource provision form."),
    )
    resource_options = models.JSONField(
        blank=True,
        default=dict,
        help_text=_("Fields describing resource report form."),
    )
    plugin_options = models.JSONField(
        blank=True,
        default=dict,
        help_text=_(
            "Public data used by specific plugin, such as storage mode for OpenStack."
        ),
    )
    secret_options = SecretOptionsField(
        blank=True,
        default=dict,
        help_text=_(
            "Private data used by specific plugin, such as credentials and hooks."
        ),
    )
    backend_id_rules = models.JSONField(
        blank=True,
        default=dict,
        help_text=_(
            "Validation rules for resource backend_id: format regex and uniqueness scope."
        ),
    )
    agent_configuration = models.JSONField(
        blank=True,
        default=dict,
        help_text=_(
            "Site agent side of the offering without its secrets: the backend of "
            "each role, backend settings and agent-only component fields."
        ),
    )
    # Where the offering came from, when it was created from an offering
    # template: a copy, so editing the template changes nothing here.
    template = models.ForeignKey(
        "OfferingTemplate",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="offerings",
    )
    template_version = models.PositiveIntegerField(null=True, blank=True)
    template_parameters = models.JSONField(
        blank=True,
        default=dict,
        help_text=_(
            "The parameter values the offering was created from its template "
            "with. Parameters never fill a secret."
        ),
    )

    privacy_policy_link = models.URLField(blank=True)
    helpdesk_url = models.URLField(blank=True)
    documentation_url = models.URLField(blank=True)
    country = models.CharField(max_length=2, blank=True)
    type = models.CharField(max_length=100)
    state = FSMIntegerField(default=States.DRAFT, choices=States.CHOICES)
    paused_reason = models.TextField(blank=True)
    organization_groups = models.ManyToManyField(
        structure_models.OrganizationGroup, related_name="offerings", blank=True
    )
    tags = models.ManyToManyField(
        "Tag",
        related_name="offerings",
        blank=True,
    )
    profile = models.ForeignKey(
        "OfferingProfile",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="offerings",
        help_text=_(
            "Service profile (logical grouping). When set, the offering's "
            "user-role catalog is reconciled from the profile and managed "
            "centrally by staff. Leave empty for per-offering custom roles."
        ),
    )

    # If offering is not shared, it is available only to following user categories:
    # 1) staff user;
    # 2) global support user;
    # 3) users with active permission in original customer;
    # 4) users with active permission in related project.
    shared = models.BooleanField(
        default=True, help_text=_("Accessible to all customers.")
    )

    billable = models.BooleanField(
        default=True, help_text=_("Purchase and usage is invoiced.")
    )
    support_per_user_consumption_limitation = models.BooleanField(
        default=False, help_text=_("Set per user limits for resource components.")
    )
    access_url = models.URLField(
        help_text=_("Publicly accessible offering access URL"), blank=True
    )

    objects: managers.OfferingManager = managers.OfferingManager()
    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(
            fields=[
                "compliance_checklist",
                "state",
                "options",
                "resource_options",
                "plugin_options",
                "secret_options",
                "name",
                "profile",
            ]
        ),
    )

    class Permissions:
        customer_path = "customer"

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Offering")
        ordering = ["name", "id"]
        indexes = [
            Index(fields=["customer", "state"], name="mp_offering_customer_state_idx"),
            Index(fields=["name"], name="mp_offering_name_idx"),
        ]

    class Quotas(quotas_models.QuotaModelMixin.Quotas):
        order_count = quotas_fields.CounterQuotaField(
            target_models=_order_target_models,
            path_to_scope="offering",
        )
        active_users_count = quotas_fields.QuotaField()
        total_users_count = quotas_fields.QuotaField()
        accepted_consents_count = quotas_fields.QuotaField()
        revoked_consents_count = quotas_fields.QuotaField()
        total_consents_count = quotas_fields.QuotaField()
        revoked_consents_today = quotas_fields.QuotaField()

    @transition(
        field=state,
        source=[States.DRAFT, States.PAUSED, States.UNAVAILABLE],
        target=States.ACTIVE,
        conditions=[offering_has_plans],
    )
    def activate(self):
        pass

    @transition(field=state, source=States.ACTIVE, target=States.PAUSED)
    def pause(self):
        pass

    @transition(
        field=state,
        source=States.PAUSED,
        target=States.ACTIVE,
        conditions=[offering_has_plans],
    )
    def unpause(self):
        pass

    @transition(field=state, source=States.ACTIVE, target=States.UNAVAILABLE)
    def make_unavailable(self):
        pass

    @transition(field=state, source=States.UNAVAILABLE, target=States.ACTIVE)
    def make_available(self):
        pass

    @transition(field=state, source="*", target=States.ARCHIVED)
    def archive(self):
        pass

    @transition(field=state, source="*", target=States.DRAFT)
    def draft(self):
        pass

    def __str__(self):
        return str(self.name)

    @classmethod
    def get_url_name(cls):
        return "marketplace-provider-offering"

    @cached_property
    def service_provider(self):
        """The ServiceProvider row for this offering's customer, if there is one.

        Through the reverse one-to-one rather than a filter, so a caller can
        ``select_related("customer__serviceprovider")`` and pay nothing here at
        all. Cached because resolve_account_setting consults it once per
        setting -- scope, username policy, homedir prefix, login shell -- which
        was four identical queries for every offering. A project-scoped
        private offering has no customer, and so no provider.
        """
        if self.customer_id is None:
            return None
        try:
            return self.customer.serviceprovider
        except ServiceProvider.DoesNotExist:
            return None

    #: The account settings and what each resolves to when neither the offering
    #: nor its provider sets it -- the behaviour every offering had before
    #: either could. Each is keyed by the same name in the offering's
    #: ``plugin_options`` and the provider's ``account_options``; both are
    #: validated by ``AccountOptionsSerializer``.
    ACCOUNT_SETTING_DEFAULTS = {
        "account_scope": AccountScopes.OFFERING,
        "username_generation_policy": "service_provider",
        "homedir_prefix": "/home/",
        "login_shell": "/bin/bash",
        "username_anonymized_prefix": "waldur_",
    }

    def resolve_account_setting_with_source(
        self, name: str, default=None, plugin_options=None, provider_options=None
    ) -> tuple[Any, str]:
        """An account setting's value and where it came from.

        The offering's value wins, else the provider's, else ``default`` --
        which falls back to :attr:`ACCOUNT_SETTING_DEFAULTS`. The source is one
        of :class:`AccountSettingSources`. Mirrors :meth:`PosixIdPool.resolve`
        so operators meet one rule for every account-related setting rather
        than one per field.

        ``plugin_options`` resolves against options other than the stored ones,
        such as the offering's options before a change; ``provider_options``
        against provider options other than the stored ones, such as those a
        preview proposes.
        """
        if plugin_options is None:
            plugin_options = self.plugin_options
        value = (plugin_options or {}).get(name)
        if value:
            return value, AccountSettingSources.OFFERING
        return self.resolve_inherited_account_setting(name, default, provider_options)

    def resolve_inherited_account_setting(
        self, name: str, default=None, provider_options=None
    ) -> tuple[Any, str]:
        """What an account setting resolves to without the offering's own value.

        The provider's value, else ``default`` -- which falls back to
        :attr:`ACCOUNT_SETTING_DEFAULTS`. It is what removing the offering's
        override leads to.
        """
        if provider_options is None:
            provider = self.service_provider
            provider_options = (
                (provider.account_options or {}) if provider is not None else None
            )
        if provider_options is not None:
            provider_value = provider_options.get(name)
            if provider_value:
                return provider_value, AccountSettingSources.PROVIDER
        if default is None:
            default = self.ACCOUNT_SETTING_DEFAULTS.get(name)
        return default, AccountSettingSources.DEFAULT

    def resolve_account_setting(self, name: str, default=None):
        """Most specific value for an account setting: the offering's, else the provider's."""
        return self.resolve_account_setting_with_source(name, default)[0]

    @property
    def account_settings(self) -> dict[str, dict]:
        """Every account setting with its source and what it would inherit.

        ``{name: {"value": ..., "source": ..., "inherited": {"value": ...,
        "source": ...}}}``.
        """
        settings = {}
        for name in self.ACCOUNT_SETTING_DEFAULTS:
            value, source = self.resolve_account_setting_with_source(name)
            inherited_value, inherited_source = self.resolve_inherited_account_setting(
                name
            )
            settings[name] = {
                "value": value,
                "source": source,
                "inherited": {"value": inherited_value, "source": inherited_source},
            }
        return settings

    def resolve_account_scope(self) -> str:
        """Whether this offering's accounts are held per offering or per provider."""
        scope = self.resolve_account_setting("account_scope", AccountScopes.OFFERING)
        # An unrecognised override must not silently turn provider accounts on or
        # off; fall back to the historical behaviour.
        return scope if scope in AccountScopes.values else AccountScopes.OFFERING

    @property
    def uses_provider_accounts(self) -> bool:
        return self.resolve_account_scope() == AccountScopes.PROVIDER

    @cached_property
    def component_factors(self) -> dict[str, int]:
        # get factor from plugin components
        plugin_components = plugins.manager.get_components(self.type)
        return {c.type: c.factor for c in plugin_components}

    def _has_plan_mode(self, mode: str) -> bool:
        """Whether any plan overrides the builtin components to ``mode``."""
        if not billing_mode.offering_has_builtin_components(self):
            return False
        return self.plans.filter(billing_mode=mode).exists()

    @cached_property
    def is_usage_based(self) -> bool:
        """
        Returns True if the offering bills anything by usage under at least one plan:
        a component with USAGE billing type, or a plan whose billing mode is usage.
        Usage-based components are reported periodically and charged based on consumption.
        """
        return self.components.filter(
            billing_type=BillingTypes.USAGE
        ).exists() or self._has_plan_mode(BillingModes.USAGE)

    def get_limit_components(
        self, plan: "Plan | None" = None
    ) -> dict[str, "OfferingComponent"]:
        """Components whose quantity is a user-requested limit.

        With ``plan`` the answer is resolved for that plan. Without it the
        union over the stored components and every plan's mode is returned,
        for callers that have no plan in hand.
        """
        if plan is not None:
            return billing_mode.resolve_plan(plan).limit_components
        result = billing_mode.resolve_offering(self).limit_components
        if self._has_plan_mode(BillingModes.LIMIT):
            for component in self.components.filter(billed_per_plan=True):
                result.setdefault(component.type, component)
        return result

    @cached_property
    def is_limit_based(self) -> bool:
        """
        Returns True if the offering bills anything on limits under at least one plan
        and the plugin supports updating limits. Limit-based components define a maximum
        quota that can be dynamically adjusted by the user.
        """
        if not plugins.manager.can_update_limits(self.type):
            return False
        return self.components.filter(
            billing_type=BillingTypes.LIMIT
        ).exists() or self._has_plan_mode(BillingModes.LIMIT)

    @property
    def is_private(self) -> bool:
        return not self.billable and not self.shared

    def configured_grace_period_days(self) -> int | None:
        """The offering's own grace length, or None when it does not set one.

        None keeps today's split: the project clock inherits, the resource clock
        is a hard stop. ``disable_grace_period`` true is 0 when the new key is
        absent, so rows written before the key existed keep their meaning.
        """
        return self.grace_period_days_from(self.plugin_options)

    @staticmethod
    def grace_period_days_from(plugin_options) -> int | None:
        """``configured_grace_period_days`` for options not saved on an offering.

        A length that is not a whole number of days, written outside the
        serializer, is read as unset, the same as ``ResourceFilter`` does.
        """
        options = plugin_options or {}
        days = options.get("grace_period_days")
        if isinstance(days, str) and days.isascii() and days.isdigit():
            days = int(days)
        # The filter casts at most nine digits; anything longer is not a length.
        if isinstance(days, int) and not isinstance(days, bool) and 0 <= days < 10**9:
            return days
        if options.get("disable_grace_period"):
            return 0
        return None

    def get_datacite_title(self) -> str:
        return self.name

    def get_datacite_creators_name(self) -> str:
        return self.customer.name

    def get_datacite_description(self) -> str:
        return self.description

    def get_datacite_publication_year(self) -> int:
        return self.created.year

    def get_datacite_url(self) -> str:
        return core_utils.format_homeport_link(
            "marketplace-public-offering/{offering_uuid}/", offering_uuid=self.uuid.hex
        )

    def get_users(self, role=None):
        return get_users(self, role)

    @classmethod
    def get_permitted_objects(cls, user):
        return cls.objects.all().filter_for_user(user)

    def update_terms_of_service(
        self, new_terms, new_version=None, requires_reconsent=False
    ):
        """Update terms of service for the offering."""
        tos_config, created = self.terms_of_service_configs.update_or_create(
            is_active=True,
            defaults={
                "terms_of_service": new_terms,
                "version": new_version or "",
                "requires_reconsent": requires_reconsent,
            },
        )

    def has_terms_of_service(self):
        """Check if the offering has terms of service."""
        return self.terms_of_service_configs.filter(is_active=True).exists()

    def get_active_consents(self):
        """Get all active consents for this offering."""
        return self.user_consents.filter(revocation_date__isnull=True)

    def check_user_consent(self, user):
        """Check if a user has active consent for this offering."""
        try:
            consent = self.user_consents.get(user=user, revocation_date__isnull=True)
            return consent
        except UserOfferingConsent.DoesNotExist:
            return None


class UserOfferingConsent(TimeStampedModel, core_models.UuidMixin, LoggableMixin):
    """
    User consent to Terms of Service for specific offerings

    Tracks user consent to offering terms of service. Provides
    comprehensive consent tracking for legal compliance and user transparency.
    """

    user = models.ForeignKey(
        core_models.User, on_delete=models.CASCADE, related_name="offering_consents"
    )
    offering = models.ForeignKey(
        Offering, on_delete=models.CASCADE, related_name="user_consents"
    )
    agreement_date = models.DateTimeField(auto_now_add=True)
    version = models.CharField(max_length=50, blank=True)
    revocation_date = models.DateTimeField(null=True, blank=True)
    tracker = cast(
        FieldInstanceTracker, FieldTracker(fields=["revocation_date", "version"])
    )

    class Meta:
        app_label = "marketplace"
        ordering = ["-created", "id"]
        unique_together = (
            "user",
            "offering",
        )
        verbose_name = _("User offering consent")

    def get_log_fields(self):
        return ("uuid", "version", "agreement_date", "revocation_date")

    def __str__(self):
        return f"{self.user.username} - {self.offering.name}"

    @classmethod
    def get_url_name(cls):
        return "marketplace-user-offering-consent"

    def revoke(self):
        self.revocation_date = timezone.now()
        self.save()

    @property
    def is_revoked(self):
        """Check if the consent has been revoked."""
        return self.revocation_date is not None


class OfferingTermsOfService(TimeStampedModel, core_models.UuidMixin):
    offering = models.ForeignKey(
        Offering, on_delete=models.CASCADE, related_name="terms_of_service_configs"
    )
    terms_of_service = models.TextField(blank=True)
    terms_of_service_link = models.URLField(blank=True)
    version = models.CharField(max_length=50, blank=True)
    is_active = models.BooleanField(default=False)
    requires_reconsent = models.BooleanField(
        default=False,
        help_text="If True, user will be asked to re-consent to the terms of service when the terms of service are updated.",
    )
    grace_period_days = models.PositiveIntegerField(
        default=60,
        help_text="Number of days before outdated consents are automatically revoked. Only applies when requires_reconsent=True.",
    )

    tracker = cast(FieldInstanceTracker, FieldTracker())

    class Meta:
        app_label = "marketplace"
        ordering = ["-created", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["offering"],
                condition=models.Q(is_active=True),
                name="unique_active_terms_per_offering",
            )
        ]

    @property
    def grace_period_end(self):
        if not self.requires_reconsent or not self.is_active:
            return None
        return self.created + timedelta(days=self.grace_period_days)

    def is_grace_period_active(self):
        end_date = self.grace_period_end
        if not end_date:
            return False
        return timezone.now() < end_date

    @property
    def collected_attributes(self):
        """Return list of user attributes that will be collected for this offering."""
        return OfferingUserAttributeConfig.get_exposed_fields_for_offering(
            self.offering
        )


class UserAttributeConfigBase(TimeStampedModel, core_models.UuidMixin):
    """
    Abstract base for models that configure which user attributes are exposed/visible.
    All common personal-data fields live here; subclasses add their FK and unique fields.
    Defaults match the original OfferingUserAttributeConfig defaults for backward
    compatibility (username, full_name, email, registration_method are exposed).
    """

    # Subclasses override to wire up the generic resolver.
    SCOPE_RELATED_NAME: str = ""  # OneToOne reverse accessor name on the scope object
    DEFAULT_CONSTANCE_KEY: str = "DEFAULT_OFFERING_USER_ATTRIBUTES"
    DEFAULT_FALLBACK = ("username", "full_name", "email")
    # Convention: every personal-data toggle on this base is named expose_<attr>.
    EXPOSE_PREFIX = "expose_"

    expose_full_name = models.BooleanField(default=True)
    expose_organization = models.BooleanField(default=False)
    expose_organization_country = models.BooleanField(default=False)
    expose_email = models.BooleanField(default=True)
    expose_affiliations = models.BooleanField(default=False)
    expose_organization_type = models.BooleanField(default=False)
    expose_nationality = models.BooleanField(default=False)
    expose_nationalities = models.BooleanField(default=False)
    expose_country_of_residence = models.BooleanField(default=False)
    expose_eduperson_assurance = models.BooleanField(default=False)
    expose_identity_source = models.BooleanField(default=False)
    expose_username = models.BooleanField(default=True)
    expose_registration_method = models.BooleanField(default=True)
    expose_phone_number = models.BooleanField(default=False)
    expose_job_title = models.BooleanField(default=False)
    expose_gender = models.BooleanField(default=False)
    expose_personal_title = models.BooleanField(default=False)
    expose_place_of_birth = models.BooleanField(default=False)
    expose_address = models.BooleanField(default=False)
    expose_organization_registry_code = models.BooleanField(default=False)
    expose_organization_vat_code = models.BooleanField(default=False)
    expose_organization_address = models.BooleanField(default=False)
    expose_civil_number = models.BooleanField(default=False)
    expose_birth_date = models.BooleanField(default=False)
    expose_active_isds = models.BooleanField(default=False)
    # POSIX identity from the identity provider (used by offerings whose
    # uid_source/gid_source is 'user_attribute').
    expose_uid_number = models.BooleanField(default=False)
    expose_primary_gid = models.BooleanField(default=False)

    class Meta:
        abstract = True

    @classmethod
    def _iter_expose_fields(cls):
        """Yield every Django field on the model that follows the expose_<attr> convention."""
        prefix = cls.EXPOSE_PREFIX
        for field in cls._meta.fields:
            if field.name.startswith(prefix):
                yield field

    @classmethod
    def get_attribute_names(cls) -> list[str]:
        """Return every attribute name (without expose_ prefix) this config governs."""
        prefix = cls.EXPOSE_PREFIX
        return [field.name[len(prefix) :] for field in cls._iter_expose_fields()]

    @staticmethod
    def hidden_serializer_fields(
        exposed_attributes: Iterable[str],
        field_map: Mapping[str, str],
        extra_fields: Mapping[str, Iterable[str]] | None = None,
    ) -> set[str]:
        """The serializer fields to leave out when only ``exposed_attributes`` are exposed.

        ``field_map`` names each attribute's serializer field; ``extra_fields``
        names the fields shown only together with an attribute (the first and
        last name with the full name). A field is left out unless an exposed
        attribute brings it; a field no attribute names is never left out.
        """
        extra_fields = extra_fields or {}
        exposed = set(exposed_attributes)
        shown = {field_map[attr] for attr in exposed if attr in field_map}
        for attr in exposed:
            shown.update(extra_fields.get(attr, ()))
        governed = set(field_map.values())
        for names in extra_fields.values():
            governed.update(names)
        return governed - shown

    def get_exposed_fields(self) -> list[str]:
        """Return list of attribute names (without expose_ prefix) that are enabled."""
        prefix = type(self).EXPOSE_PREFIX
        return [
            field.name[len(prefix) :]
            for field in self._iter_expose_fields()
            if getattr(self, field.name)
        ]

    @classmethod
    def get_exposed_fields_for_scope(
        cls, scope_obj, default_attributes=None
    ) -> list[str]:
        """Get exposed fields for a scope object (offering, call, ...).

        Falls back to the subclass-configured Constance key, then to the
        hardcoded DEFAULT_FALLBACK. When iterating many scopes, pre-fetch the
        Constance value once and pass it as default_attributes to avoid
        repeated DB lookups.
        """
        if not cls.SCOPE_RELATED_NAME:
            raise NotImplementedError(f"{cls.__name__} must define SCOPE_RELATED_NAME")
        try:
            config = getattr(scope_obj, cls.SCOPE_RELATED_NAME)
        except cls.DoesNotExist:
            config = None
        if config is not None:
            return config.get_exposed_fields()
        if default_attributes is not None:
            return default_attributes
        return getattr(constance_config, cls.DEFAULT_CONSTANCE_KEY) or list(
            cls.DEFAULT_FALLBACK
        )

    @classmethod
    def get_default_exposed_fields(cls) -> list[str]:
        """Return the Constance-derived list of attribute names exposed by default."""
        return getattr(constance_config, cls.DEFAULT_CONSTANCE_KEY) or list(
            cls.DEFAULT_FALLBACK
        )

    @classmethod
    def get_default_exposure_flags(cls) -> dict[str, bool]:
        """Return {expose_<attr>: bool} for every expose_* field on the model,
        with values derived from the subclass's Constance default. Used to seed
        a freshly-created config row so unspecified booleans don't fall back to
        model-level default=True values silently.
        """
        prefix = cls.EXPOSE_PREFIX
        exposed = set(cls.get_default_exposed_fields())
        return {
            field.name: field.name[len(prefix) :] in exposed
            for field in cls._iter_expose_fields()
        }


class OfferingUserAttributeConfig(UserAttributeConfigBase):
    """
    Configures which user attributes an offering exposes to its service provider.
    Supports GDPR compliance by declaring personal data processing.
    """

    SCOPE_RELATED_NAME = "user_attribute_config"
    DEFAULT_CONSTANCE_KEY = "DEFAULT_OFFERING_USER_ATTRIBUTES"

    offering = models.OneToOneField(
        Offering,
        on_delete=models.CASCADE,
        related_name="user_attribute_config",
    )

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Offering user attribute config")
        verbose_name_plural = _("Offering user attribute configs")

    def __str__(self):
        return f"User attribute config for {self.offering}"

    @classmethod
    def get_url_name(cls):
        return "marketplace-offering-user-attribute-config"

    @classmethod
    def get_exposed_fields_for_offering(
        cls, offering, default_attributes=None
    ) -> list[str]:
        return cls.get_exposed_fields_for_scope(offering, default_attributes)


class OfferingComponent(
    core_models.UuidMixin,
    common_mixins.ProductCodeMixin,
    BaseComponent,
    core_mixins.ScopeMixin,
    core_models.BackendMixin,
):
    """
    Offering-specific component with billing configuration.

    Extends BaseComponent with billing configuration, limits, and validation.
    Supports different billing types (fixed, usage, limit) and provides
    comprehensive component management for offerings.
    """

    components: models.Manager["PlanComponent"]

    class Meta:
        app_label = "marketplace"
        unique_together = ("type", "offering")
        ordering = ["name", "id"]

    tracker = cast(FieldInstanceTracker, FieldTracker())
    offering = models.ForeignKey(
        on_delete=models.CASCADE, to=Offering, related_name="components"
    )
    parent = models.ForeignKey(
        on_delete=models.CASCADE, to=CategoryComponent, null=True, blank=True
    )
    billing_type = models.CharField(
        choices=BillingTypes.CHOICES, default=BillingTypes.FIXED, max_length=5
    )
    billed_per_plan = models.BooleanField(
        default=False,
        help_text=(
            "The plan's billing mode decides how this component is billed, and "
            "billing_type above is only what it falls back to. Set for the "
            "components a plugin provides; a component the provider adds keeps "
            "its own accounting type under every plan."
        ),
    )
    # limit_period and limit_amount fields are used if billing_type is USAGE or LIMIT
    limit_period = models.CharField(
        choices=LimitPeriods.CHOICES, default=LimitPeriods.MONTH, max_length=10
    )
    # The bounds are Decimal rather than integer so a component that accepts a
    # fractional limit can also describe one: a minimum of 0.5, a default of
    # 0.1, a quota cap of 10.5. decimal_places matches ComponentQuota and
    # MAX_LIMIT_DECIMAL_PLACES, so a bound can always express any limit the
    # component is allowed to hold. They are rendered as JSON numbers rather
    # than DRF's default decimal strings — see LimitBoundField.
    limit_amount = models.DecimalField(
        max_digits=20, decimal_places=2, blank=True, null=True
    )
    # Opt-in precision for the limits a customer may request. Zero keeps the
    # component integer-only, which is what every backend that maps a limit onto
    # an integer quota requires; a plugin declaring max_limit_decimal_places
    # caps what a provider may configure here. The ceiling is two places because
    # ComponentQuota and ResourceComponentUsageSummary store limits with
    # decimal_places=2, so anything finer would round there while
    # InvoiceItem.quantity kept it.
    limit_decimal_places = models.PositiveSmallIntegerField(
        default=0,
        validators=[MaxValueValidator(MAX_LIMIT_DECIMAL_PLACES)],
        help_text=_(
            "Number of decimal places accepted for this component's limit. "
            "0 keeps the limit integer-only."
        ),
    )
    # Only meaningful on usage-based components; see marketplace/spending_limits.py.
    spending_limit_periods = models.JSONField(
        blank=True,
        default=dict,
        help_text=_(
            "Periods for which customers can set a spending limit on this "
            "usage-based component, each with an optional default and maximum: "
            '{"day": {"default": 20, "maximum": 100}, "month": {}}. '
            "Empty when customers cannot set spending limits."
        ),
    )
    # unit_factor is for metadata only and is not involved in any computations in Mastermind
    unit_factor = models.IntegerField(
        default=1,
        help_text=_("The conversion factor from backend units to measured_unit"),
    )
    # max_value and min_value fields are used if billing_type is LIMIT
    max_value = models.DecimalField(
        max_digits=20, decimal_places=2, blank=True, null=True
    )
    min_value = models.DecimalField(
        max_digits=20, decimal_places=2, blank=True, null=True
    )
    max_available_limit = models.DecimalField(
        max_digits=20, decimal_places=2, blank=True, null=True
    )
    # Checked only where the consumer changes limits (see
    # utils.validate_limit_increase_only); the provider, staff, the site agent
    # and awards may still lower them.
    limit_increase_only = models.BooleanField(
        default=False,
        help_text=_(
            "If set, a consumer cannot lower this component's limit below "
            "the resource's current limit."
        ),
    )
    # is_boolean field allows to render checkbox in UI which set limit amount to 1
    is_boolean = models.BooleanField(default=False)
    # default_limit field is used by UI to prefill limit values
    default_limit = models.DecimalField(
        max_digits=20, decimal_places=2, blank=True, null=True
    )
    # following fields are used for prepaid billing
    is_prepaid = models.BooleanField(default=False)
    overage_component = models.ForeignKey(
        on_delete=models.CASCADE, to="OfferingComponent", null=True, blank=True
    )
    min_prepaid_duration = models.IntegerField(blank=True, null=True)
    max_prepaid_duration = models.IntegerField(blank=True, null=True)
    prepaid_duration_step = models.PositiveIntegerField(
        blank=True,
        null=True,
        default=None,
        help_text=_(
            "Step size in months for the initial prepaid duration at order creation. "
            "If set, only multiples of this value (starting from min_prepaid_duration) "
            "are valid. Defaults to 1 (any value between min and max)."
        ),
    )
    min_renewal_duration = models.PositiveIntegerField(
        blank=True,
        null=True,
        help_text=_("Minimum number of months allowed for a renewal."),
    )
    max_renewal_duration = models.PositiveIntegerField(
        blank=True,
        null=True,
        help_text=_("Maximum number of months allowed for a renewal."),
    )
    renewal_duration_step = models.PositiveIntegerField(
        blank=True,
        null=True,
        help_text=_(
            "Step size in months for renewal. Only multiples of this value "
            "(starting from min_renewal_duration) are valid. Defaults to 1."
        ),
    )
    objects = managers.MixinManager("scope")

    def save(self, *args, **kwargs):
        if not self.limit_period:
            self.limit_period = LimitPeriods.MONTH
        super().save(*args, **kwargs)

    @property
    def is_builtin(self) -> bool:
        """The API's older name for ``billed_per_plan``.

        It used to ask the plugin registry whether this component's type is one
        the plugin declares, which left out the OpenStack per-volume-type
        quotas: they are created by the volume type sync rather than declared,
        so the API called them provider components while the billing resolver
        treated them as builtin. Reading the stored flag makes the two agree.
        """
        return self.billed_per_plan

    def __str__(self):
        return str(self.name)


class Plan(
    core_models.BackendMixin,
    core_models.UuidMixin,
    TimeStampedModel,
    core_models.NameMixin,
    core_models.DescribableMixin,
    common_mixins.UnitPriceMixin,
    common_mixins.ProductCodeMixin,
    core_mixins.ScopeMixin,
    LoggableMixin,
):
    """
    Pricing plan model with component-based pricing.

    Defines pricing plans for offerings with component-based pricing,
    organization group restrictions, and cost estimation capabilities.
    Supports different billing types and pricing models.
    """

    """
    Plan unit price is computed as a sum of its fixed components'
    price multiplied by component amount when offering with plans
    is created via REST API. Usage-based components don't contribute to plan price.
    It is assumed that plan price is updated manually when plan component is managed via Django ORM.
    """

    id: int
    components: models.Manager["PlanComponent"]

    offering = models.ForeignKey(
        on_delete=models.CASCADE, to=Offering, related_name="plans"
    )
    archived = models.BooleanField(
        default=False, help_text=_("Forbids creation of new resources.")
    )
    billing_mode = models.CharField(
        max_length=10,
        choices=BillingModes.CHOICES,
        default=BillingModes.INHERIT,
        help_text=_(
            "Overrides how the offering's builtin components are billed under "
            "this plan. Custom components keep their own accounting type."
        ),
    )
    objects = managers.MixinManager("scope")
    max_amount = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        validators=[MinValueValidator(1)],
        help_text=_(
            "Maximum number of plans that could be active. "
            "Plan is disabled when maximum amount is reached."
        ),
    )
    organization_groups = models.ManyToManyField(
        structure_models.OrganizationGroup, related_name="plans", blank=True
    )
    objects = managers.PlanManager()
    tracker = cast(FieldInstanceTracker, FieldTracker())

    class Meta:
        app_label = "marketplace"
        ordering = ["name", "id"]

    @classmethod
    def get_url_name(cls):
        return "marketplace-plan"

    class Permissions:
        customer_path = "offering__customer"

    def get_estimate(
        self, limits=None, start_date=None, end_date=None, duration_months=None
    ):
        """Estimate total cost for given limits.

        For prepaid components, multiplies by the subscription's length in
        months (``pricing.periods.prepaid_term_months``). The dates win: with
        both, the length is the calendar months between them, a partial month
        as the fraction of its own days (``core_utils.calendar_months``), as
        the purchase is billed. ``duration_months``, a stated length, prices it
        only without them: pass ``start_date=None`` to price by the stated
        length while the term's start is not known. With neither, a single period is returned.
        """

        cost = self.unit_price

        if limits:
            components_map = self.offering.get_limit_components(self)
            component_prices = {
                c.component.type: c.price for c in self.components.all()
            }

            factors = self.offering.component_factors

            resolved = billing_mode.resolve_plan(self)

            for key, component in components_map.items():
                price = component_prices.get(key, 0)
                limit = limits.get(key, 0)
                factor = factors.get(key, 1)
                per_unit = Decimal(price) * Decimal(str(limit)) / Decimal(str(factor))

                effective = resolved.get(key)
                is_prepaid = effective.is_prepaid if effective else component.is_prepaid
                if is_prepaid:
                    months = pricing_periods.prepaid_term_months(
                        start_date, end_date, duration_months
                    )
                    if months is not None:
                        # The units, to the precision the invoice item stores,
                        # and the price rounded up to the cent as the item is.
                        units = (
                            Decimal(str(limit)) / Decimal(str(factor)) * months
                        ).quantize(
                            Decimal(1).scaleb(-common_mixins.PRICE_DECIMAL_PLACES)
                        )
                        per_unit = quantize_price(Decimal(price) * units)

                cost += per_unit

        return cost

    def __str__(self):
        return str(self.name)

    @property
    def fixed_price(self) -> float:
        return self.sum_components(BillingTypes.FIXED)

    @property
    def init_price(self) -> float:
        return self.sum_components(BillingTypes.ONE_TIME)

    @property
    def non_prepaid_init_price(self) -> float:
        """Activation fee excluding prepaid ONE_TIME components.

        Prepaid ONE_TIME components are already accounted for in
        get_estimate() with the duration multiplier. This avoids
        double-counting them via init_price.
        """
        resolved = billing_mode.resolve_plan(self)

        def is_plain_one_time(component) -> bool:
            effective = resolved.get(component.type)
            if effective is None:
                return (
                    component.billing_type == BillingTypes.ONE_TIME
                    and not component.is_prepaid
                )
            return (
                effective.billing_type == BillingTypes.ONE_TIME
                and not effective.is_prepaid
            )

        cached = self._cached_components()
        if cached is not None:
            return self._sum_prices(
                item for item in cached if is_plain_one_time(item.component)
            )
        # The plan's billing mode can turn a builtin component prepaid, which
        # SQL cannot see, so the filter happens in Python.
        return self._sum_prices(
            item
            for item in self.components.select_related("component")
            if item.component and is_plain_one_time(item.component)
        )

    @property
    def switch_price(self) -> float:
        return self.sum_components(BillingTypes.ON_PLAN_SWITCH)

    def sum_components(self, billing_type) -> float:
        cached = self._cached_components()
        if cached is not None:
            return self._sum_prices(
                item for item in cached if item.component.billing_type == billing_type
            )
        components = self.components.filter(component__billing_type=billing_type)
        return (
            components.aggregate(
                sum=models.Sum(models.F("price") * models.F("amount"))
            )["sum"]
            or 0
        )

    def _cached_components(self):
        """Prefetched components, or None when the caller did not prefetch.

        ``.filter().aggregate()`` always issues a query, so the price
        properties would defeat a prefetch built by
        ``utils.get_plans_available_for_user`` and cost two queries per plan
        during serialization.
        """
        return getattr(self, "_prefetched_objects_cache", {}).get("components")

    @staticmethod
    def _sum_prices(items) -> float:
        # SUM(price * amount) skips rows where either side is NULL; treating
        # them as zero here adds the same nothing to the total.
        return sum((item.price or 0) * (item.amount or 0) for item in items)

    @property
    def has_connected_resources(self) -> bool:
        return offering_resources.get().plan_has_resources(self)

    @property
    def is_active(self) -> bool:
        if not self.max_amount:
            return True
        usage = offering_resources.get().plan_live_resource_count(self)
        return self.max_amount > usage

    def get_log_fields(self):
        return (
            "name",
            "uuid",
            "offering",
        )


class PlanComponent(LoggableMixin, models.Model):
    """
    Component pricing within plans.

    Defines pricing for individual components within plans with
    amount, price, and future price tracking. Used for detailed
    cost calculation and billing management.
    """

    class Meta:
        app_label = "marketplace"
        unique_together = ("plan", "component")
        ordering = ["component__name", "id"]

    plan = models.ForeignKey(
        on_delete=models.CASCADE, to=Plan, related_name="components"
    )
    component = models.ForeignKey(
        on_delete=models.CASCADE,
        to=OfferingComponent,
        related_name="components",
        null=True,
    )
    amount = models.PositiveIntegerField(default=0)
    price = models.DecimalField(
        default=0,
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
        validators=[MinValueValidator(Decimal("0"))],
        verbose_name=_("Price per unit per billing period."),
    )
    future_price = models.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
        validators=[MinValueValidator(Decimal("0"))],
        verbose_name=_("Price per unit for future month."),
        null=True,
    )
    discount_formula = models.TextField(
        blank=True,
        default="",
        help_text=_(
            "Volume discount formula evaluated with the billed quantity bound "
            "to `usage`; returns a discount percentage (clamped to 0-100). "
            "Empty means no discount. Example: '10 if usage >= 100 else 0'."
        ),
    )
    discount_aggregation = models.CharField(
        max_length=10,
        choices=DiscountAggregations.CHOICES,
        default=DiscountAggregations.PER_CUSTOMER,
        help_text=_(
            "Whether the volume discount is computed on a single resource's "
            "usage or aggregated across all of the customer's resources of "
            "this offering."
        ),
    )
    tracker = cast(FieldInstanceTracker, FieldTracker())

    def get_discount_percent(self, usage) -> Decimal:
        """Evaluate the discount formula for a billed quantity and return a
        percentage clamped to [0, 100]. Returns 0 when no formula is set.

        Raises common.formula.FormulaError on a broken formula — billing
        callers log and skip so month close is never blocked.
        """
        if not self.discount_formula.strip():
            return Decimal("0")
        percent = common_formula.evaluate(self.discount_formula, usage=usage)
        return max(Decimal("0"), min(Decimal("100"), percent))

    @property
    def has_connected_resources(self):
        return self.plan.has_connected_resources

    def __str__(self):
        name = self.component and self.component.name
        if name:
            return f"{name}, plan: {self.plan.name}"
        return "for plan: %s" % self.plan.name

    def get_log_fields(self):
        return (
            "plan",
            "component",
            "amount",
            "price",
            "future_price",
        )


def with_plan_serialization_hints(queryset):
    """Preload what BasePlanSerializer reads for every plan.

    Six of its method fields iterate ``plan.components.all()`` and dereference
    ``component``, and ``get_resources_count`` counts resources per plan, so
    without this the cost grows with plans x components. Its plan URL reads
    the offering, so that comes along too.

    Apply it to the plan queryset itself -- directly, or as the queryset of a
    ``Prefetch("plan", ...)`` on rows that point at a plan: a ``.filter()``
    discards any prefetch cache built further up.
    """
    resources_count = offering_resources.get().plan_resource_count_subquery()
    return (
        queryset.select_related("offering")
        .prefetch_related(
            Prefetch(
                "components",
                queryset=PlanComponent.objects.select_related("component"),
            ),
            "organization_groups",
        )
        .annotate(
            # Subquery yields NULL when a plan has no resources; the .count()
            # this replaces yielded 0.
            resources_count=Coalesce(Subquery(resources_count), 0),
        )
    )


class Screenshot(
    core_models.UuidMixin,
    core_models.DescribableMixin,
    TimeStampedModel,
    core_models.NameMixin,
    core_models.BackendMixin,
):
    """
    Visual content for offerings.

    Provides screenshot functionality for offerings with image
    and thumbnail support. Used for visual presentation of
    offerings in the marketplace.
    """

    image = models.ImageField(upload_to=get_upload_path)
    thumbnail = models.ImageField(upload_to=get_upload_path, editable=False, null=True)
    offering = models.ForeignKey(
        on_delete=models.CASCADE, to=Offering, related_name="screenshots"
    )

    class Permissions:
        customer_path = "offering__customer"

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Screenshot")

    def __str__(self):
        return str(self.name)

    @classmethod
    def get_url_name(cls):
        return "marketplace-screenshot"


class AccessSubnetOfferingScope(core_models.UuidMixin, LoggableMixin):
    """Marks one of an organization's access subnets as applying to an offering.

    The address, its description and its provenance live on
    ``structure.AccessSubnet``; this table only records which offerings that
    single entry is trusted for. Splitting it this way keeps the address list
    unified for the consumer while leaving ``structure`` with no knowledge of
    the marketplace — the dependency points this way only.

    The scope applies to every resource the customer holds of the offering,
    including ones created later. By default it is advisory metadata exported
    for external firewalls guarding the backend entities those resources map to
    (e.g. S3 buckets); Waldur does not act on it. If the offering enables the
    ``conceal_subnet_restricted_resources`` plugin option, Waldur additionally
    hides the customer's resources of that offering from the consumer API for
    callers whose address is in none of the scoped subnets.

    Only offerings that opt in via ``enable_resource_access_subnets`` and that
    the customer actually consumes may be scoped; both rules are enforced in the
    serializer.
    """

    access_subnet = models.ForeignKey(
        structure_models.AccessSubnet,
        on_delete=models.CASCADE,
        # No reverse accessor, so no marketplace-shaped attribute hangs off a
        # structure model. Callers that need an entry's offerings query this
        # table directly.
        related_name="+",
    )
    offering = models.ForeignKey(
        Offering, on_delete=models.CASCADE, related_name="access_subnet_scopes"
    )
    tracker = cast(FieldInstanceTracker, FieldTracker())
    # The concealment filter reaches the address through this table
    # (access_subnet__inet__net_contains_or_equals), so the netfields lookups
    # must be available from here as well.
    objects = NetManager()

    class Meta:
        app_label = "marketplace"
        unique_together = ("access_subnet", "offering")
        ordering = ["offering__name", "id"]

    def __str__(self):
        return f"{self.access_subnet} | {self.offering.name}"

    def get_log_fields(self):
        return "access_subnet", "offering"


class OfferingAccessSubnet(
    core_models.UuidMixin, core_models.DescribableMixin, LoggableMixin
):
    """
    Provider-defined default access subnets for an offering.

    Unlike the consumer's own access subnets (curated by them, single-host
    unless staff widens them), these are CIDR segments of any width defined by
    the service provider. They are shown read-only to consumers alongside their
    own subnets, count toward the consumer-API concealment allow-list, and are
    included in the exported firewall allow-list.
    """

    offering = models.ForeignKey(
        Offering, on_delete=models.CASCADE, related_name="default_access_subnets"
    )
    inet = CidrAddressField(null=True, blank=True)
    tracker = cast(FieldInstanceTracker, FieldTracker())
    # NetManager enables the netfields network lookups (e.g.
    # inet__net_contains_or_equals) used by the consumer-API concealment filter.
    objects = NetManager()

    class Meta:
        app_label = "marketplace"
        unique_together = ("offering", "inet")
        ordering = ["inet", "id"]

    def __str__(self):
        return self.offering.name + " | " + str(self.inet)

    def get_log_fields(self):
        return "description", "inet", "offering"


class OfferingRelease(core_models.UuidMixin, TimeStampedModel):
    """A release of what an offering delivers, with its changelog.

    Optional: an offering publishes releases only when its plugin options turn
    them on (see ``catalog.releases``). A resource names the release it runs by
    version, in ``Resource.options["release_version"]``, and not by this
    row, so the value keeps its meaning when a merge moves the resource to
    another offering.
    """

    Statuses = OfferingReleaseStatuses

    offering = models.ForeignKey(
        on_delete=models.CASCADE, to=Offering, related_name="releases"
    )
    version = models.CharField(
        max_length=100,
        help_text=_("SemVer 2.0.0 version, such as 1.2.0 or v1.2.0-rc.1."),
    )
    status = models.CharField(
        max_length=20, choices=Statuses.CHOICES, default=Statuses.AVAILABLE
    )
    released_at = models.DateTimeField(null=True, blank=True)
    changelog = models.TextField(
        blank=True, help_text=_("What the release brings, in markdown.")
    )
    min_upgrade_from = models.CharField(
        max_length=100,
        blank=True,
        help_text=_(
            "The earliest version a resource may move to this release from. "
            "Any when empty."
        ),
    )

    class Permissions:
        customer_path = "offering__customer"

    class Meta:
        app_label = "marketplace"
        constraints = [
            models.UniqueConstraint(
                fields=["offering", "version"],
                name="unique_offering_release_version",
            )
        ]

    @classmethod
    def get_url_name(cls):
        return "marketplace-offering-release"

    @property
    def is_available(self) -> bool:
        return self.status == self.Statuses.AVAILABLE

    def __str__(self):
        return f"{self.offering} {self.version}"


class OfferingFile(
    core_models.UuidMixin,
    core_models.NameMixin,
    TimeStampedModel,
):
    """
    File attachments for offerings.

    Provides file attachment functionality for offerings with
    upload management. Used for documentation, guides, and
    other supplementary materials.
    """

    offering = models.ForeignKey(
        on_delete=models.CASCADE, to=Offering, related_name="files"
    )
    file = models.FileField(upload_to="offering_files")

    class Permissions:
        customer_path = "offering__customer"

    @classmethod
    def get_url_name(cls):
        return "marketplace-offering-file"

    def __str__(self):
        return "offering: %s" % self.offering

    class Meta:
        app_label = "marketplace"


class CategoryHelpArticle(models.Model):
    """
    Help documentation linked to categories.

    Provides help documentation with URL references linked to
    specific categories. Used for contextual help and documentation
    in the marketplace interface.
    """

    title = models.CharField(max_length=255, null=True, blank=True)
    url = models.URLField()
    categories = models.ManyToManyField(Category, related_name="articles", blank=True)

    def __str__(self):
        return self.title

    class Meta:
        app_label = "marketplace"


class Tag(
    core_models.UuidMixin,
    TimeStampedModel,
):
    """Free-form tag for categorizing offerings."""

    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    created_by = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=core_models.User,
        related_name="+",
        null=True,
        blank=True,
    )

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Tag")
        ordering = ["name"]

    def __str__(self):
        return self.name

    @classmethod
    def get_url_name(cls):
        return "marketplace-tag"


class OfferingAccessEndpoint(core_models.UuidMixin, core_models.NameMixin):
    """
    Access endpoints for offerings.

    Provides access endpoint functionality for offerings with URL management.
    Used for defining access points and integration endpoints for offerings.
    """

    url = core_fields.BackendURLField()
    offering = models.ForeignKey(
        on_delete=models.CASCADE, to=Offering, related_name="endpoints"
    )

    class Meta:
        app_label = "marketplace"


class LoadedOffering(models.Model):
    """An offering a deployment loaded from its catalog file.

    ``load_offerings`` records each offering it writes here, under the name of
    the file (``source``), with a digest of the file's entry. An entry whose
    digest is unchanged is not written again, and an offering recorded for the
    file that the file no longer lists is one the file removed. Offerings
    created any other way are never recorded, so a file never removes them.
    """

    offering = models.OneToOneField(
        Offering, on_delete=models.CASCADE, related_name="loaded_from"
    )
    source = models.CharField(max_length=255, db_index=True)
    digest = models.CharField(max_length=64)
    loaded_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "marketplace"
        ordering = ["source", "offering_id"]

    def __str__(self):
        return f"{self.offering} from {self.source}"
