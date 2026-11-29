import datetime
import hashlib
import json
import logging
import math
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any, Literal, cast

from dateutil.relativedelta import relativedelta
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.validators import (
    MaxValueValidator,
    MinValueValidator,
    RegexValidator,
)
from django.db import models, transaction
from django.db.models import Index, Q, Sum
from django.db.models import signals as django_signals
from django.db.models.constraints import UniqueConstraint
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMField, FSMIntegerField, transition
from model_utils import FieldTracker
from model_utils.managers import SoftDeletableManager
from model_utils.models import SoftDeletableModel, TimeFramedModel, TimeStampedModel
from model_utils.tracker import FieldInstanceTracker
from netfields import CidrAddressField, NetManager
from rest_framework import exceptions as rf_exceptions
from reversion import revisions as reversion

import waldur_core.media.mixins
from waldur_core.configuration import config as constance_config
from waldur_core.core import fields as core_fields
from waldur_core.core import mixins as core_mixins
from waldur_core.core import models as core_models
from waldur_core.core import utils as core_utils
from waldur_core.core import validators as core_validators
from waldur_core.core.enums import ReviewStates
from waldur_core.core.models import User, generate_slug
from waldur_core.logging.mixins import LoggableMixin
from waldur_core.media.mixins import get_upload_path
from waldur_core.media.validators import FileTypeValidator, ImageValidator
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.mixins import PermissionMixin
from waldur_core.permissions.utils import get_permissions, get_scope_ids, get_users
from waldur_core.quotas import fields as quotas_fields
from waldur_core.quotas import models as quotas_models
from waldur_core.structure import models as structure_models
from waldur_core.structure.mixins import CoordinatesMixin
from waldur_mastermind.marketplace.enums import (
    MAX_LIMIT_DECIMAL_PLACES,
    AccountScopes,
    AccountSettingSources,
    BillingModes,
    BillingTypes,
    CategoryColumnWidget,
    CourseAccountState,
    DiscountAggregations,
    ImpactLevel,
    LimitPeriods,
    MaintenanceState,
    MaintenanceTimingBucket,
    MaintenanceType,
    MissingUsagePolicies,
    OfferingStates,
    OfferingUserRuntimeStates,
    OfferingUserStates,
    OrderStates,
    OrderTypes,
    RenewalLimitDecreasePolicies,
    RenewalTerms,
    ResourceApiKeyActions,
    ResourceApiKeyStates,
    ResourceStates,
    RobotAccountStates,
    ServiceAccountState,
    SpendingLimitPeriods,
    UsageLimitAction,
)

from ..common import formula as common_formula
from ..common import mixins as common_mixins
from ..common.utils import quantize_price
from . import billing_mode, managers, plugins, signals
from .attribute_types import ATTRIBUTE_TYPES
from .secret_options import SecretOptionsField

logger = logging.getLogger(__name__)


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
        return (self.account_options or {}).get(
            "account_scope"
        ) or AccountScopes.OFFERING

    @property
    def project_groups_enabled(self) -> bool:
        """Whether the provider gets one POSIX group per project using it."""
        return bool((self.account_options or {}).get("project_groups_enabled"))

    class Permissions:
        customer_path = "customer"

    class Meta:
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
        return Offering.objects.filter(
            customer=self.customer,
            state__in=[
                OfferingStates.ACTIVE,
                OfferingStates.PAUSED,
                OfferingStates.UNAVAILABLE,
            ],
        ).count()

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


InternalNameValidator = RegexValidator(
    r"^[a-zA-Z0-9_\-\/:]+$",
    message="Internal name must contain only alphanumeric characters, underscores, hyphens, and slashes.",
)

# Regex validator for internal names allowing alphanumeric characters, underscores, hyphens, and slashes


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
        unique_together = ("type", "category")

    category = models.ForeignKey(
        on_delete=models.CASCADE, to=Category, related_name="components"
    )

    def __str__(self):
        return f"{self.name}, category: {self.category.title}"


class CategoryComponentUsage(core_mixins.ScopeMixin):
    """
    Usage tracking for category components.

    Tracks usage of category components with date-based reporting
    and fixed usage override capabilities. Used for monitoring
    and reporting component consumption.
    """

    component = models.ForeignKey(on_delete=models.CASCADE, to=CategoryComponent)
    date = models.DateField()
    reported_usage = models.BigIntegerField(null=True)
    fixed_usage = models.BigIntegerField(null=True)
    objects = managers.MixinManager("scope")

    def __str__(self):
        return f"component: {str(self.component.name)}, date: {self.date}"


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
    software_catalogs: models.Manager["OfferingSoftwareCatalog"]
    user_consents: models.Manager["UserOfferingConsent"]
    terms_of_service_configs: models.Manager["OfferingTermsOfService"]
    get_state_display: Callable[
        [], Literal["Draft", "Active", "Paused", "Archived", "Unavailable"]
    ]

    class States(OfferingStates):
        pass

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
        verbose_name = _("Offering")
        ordering = ["name", "id"]
        indexes = [
            Index(fields=["customer", "state"], name="mp_offering_customer_state_idx"),
            Index(fields=["name"], name="mp_offering_name_idx"),
        ]

    class Quotas(quotas_models.QuotaModelMixin.Quotas):
        order_count = quotas_fields.CounterQuotaField(
            target_models=lambda: [Order],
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
        return scope if scope in AccountScopes.VALUES else AccountScopes.OFFERING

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

    def validate_amount(self, resource, amount, date):
        if not self.limit_period or not self.limit_amount:
            return

        usages = ComponentUsage.objects.filter(resource=resource, component=self)

        if self.limit_period == LimitPeriods.MONTH:
            usages = usages.filter(billing_period=core_utils.month_start(date))
        elif self.limit_period == LimitPeriods.QUARTERLY:
            # Convert date to datetime for quarter calculations
            if isinstance(date, timezone.datetime):
                datetime_obj = date
            else:
                datetime_obj = timezone.datetime.combine(
                    date, timezone.datetime.min.time()
                )
                datetime_obj = timezone.make_aware(datetime_obj)

            quarter_start = core_utils.get_quarter_start(datetime_obj)
            quarter_end = core_utils.get_quarter_end(datetime_obj)
            usages = usages.filter(
                billing_period__gte=quarter_start.date(),
                billing_period__lte=quarter_end.date(),
            )
        elif self.limit_period == LimitPeriods.ANNUAL:
            usages = usages.filter(billing_period__year=date.year)

        total = usages.aggregate(models.Sum("usage"))["usage__sum"] or Decimal(0)
        # total is Decimal from ComponentUsage.usage; the reported amount may
        # arrive as a float, and Decimal + float is a TypeError.
        amount = Decimal(str(amount))

        if total + amount > self.limit_amount:
            message = _("Total amount exceeds limit. Total amount: %s, limit: %s.") % (
                total + amount,
                self.limit_amount,
            )
            if self.billing_type == BillingTypes.USAGE:
                logger.warning(message)
                return
            raise rf_exceptions.ValidationError(message)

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

        For prepaid components, multiplies by the subscription's length in whole
        months. ``duration_months`` is that length where it is known outright;
        otherwise it is recovered from the span between the two dates. Prefer the
        length: a span is only true relative to the day it was measured from, so
        a subscription that starts later than today prices as the wait plus the
        period rather than the period. With neither, a single period is returned.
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
                    months = duration_months
                    if not months and start_date and end_date:
                        months = core_utils.calculate_duration_months(
                            start_date, end_date
                        )
                    if months:
                        per_unit *= months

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
        return Resource.objects.filter(plan=self).exists()

    @property
    def is_active(self) -> bool:
        if not self.max_amount:
            return True
        usage = (
            Resource.objects.filter(plan=self)
            .exclude(state=ResourceStates.TERMINATED)
            .count()
        )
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
        verbose_name = _("Screenshot")

    def __str__(self):
        return str(self.name)

    @classmethod
    def get_url_name(cls):
        return "marketplace-screenshot"


class CostEstimateMixin(models.Model):
    """
    Mixin for cost estimation functionality.

    Provides cost estimation with plan-based calculations and policy
    validation. Used for calculating costs based on limits and plans
    with policy compliance checking.
    """

    class Meta:
        abstract = True

    # Cost estimate is computed with respect to limit components
    cost = models.DecimalField(max_digits=22, decimal_places=10, null=True, blank=True)
    plan = models.ForeignKey(on_delete=models.CASCADE, to=Plan, null=True, blank=True)
    limits = models.JSONField(blank=True, default=dict)

    def _get_cost_dates(self):
        """Return (start_date, end_date) for prepaid duration calculation."""
        start_date = getattr(self, "start_date", None) or timezone.now().date()
        end_date = getattr(self, "end_date", None)
        return start_date, end_date

    def _prepaid_duration_months(self):
        """The subscription's length, where whoever created this recorded one.

        A proposal stores it on the request and it travels here with the rest of
        the attributes, which lets the cost be exact before the dates are.
        """
        # getattr, as _get_cost_dates does for start_date: not every model that
        # estimates a cost carries attributes.
        attributes = getattr(self, "attributes", None) or {}
        try:
            months = int(attributes.get("prepaid_duration_months") or 0)
        except (TypeError, ValueError):
            return None
        return months if months > 0 else None

    def init_cost(self):
        if not self.plan:
            return
        start_date, end_date = self._get_cost_dates()
        self.cost = self.plan.get_estimate(
            self.limits, start_date, end_date, self._prepaid_duration_months()
        )

        # Proactive policy validation for new resources. PolicyException is
        # a DRF ValidationError, so letting it propagate yields HTTP 400
        # from OrderCreateSerializer.create and rolls back the transaction.
        if self._should_validate_cost_policies():
            self._validate_project_cost_policies()

    def _should_validate_cost_policies(self):
        """
        Determine if we should proactively validate cost policies.

        Returns True only for NEW Resource instances (not Orders, not updates).
        """

        # Only validate for Resource instances, not Order instances
        if not isinstance(self, Resource):
            return False

        # Only validate for new resources (pk is None before first save)
        if self.pk is not None:
            return False

        # Must have a calculated cost to validate
        if self.cost is None:
            return False

        return True

    def _validate_project_cost_policies(self):
        """
        Emit signal to allow external modules to validate resource creation.

        This prevents the first resource from bypassing cost limits when policy.has_fired=False.
        External modules (e.g., policy) can subscribe to this signal and raise PolicyException.
        """
        # Emit signal with resource and cost information
        # External validators (policy module) can raise PolicyException
        signals.resource_creation_validation.send(
            sender=self.__class__, resource=self, cost=self.cost
        )


class SafeAttributesMixin(models.Model):
    """
    Mixin for safe attribute handling.

    Provides safe attribute functionality excluding secret attributes.
    Used for secure attribute access that filters out sensitive
    information like passwords and credentials.
    """

    class Meta:
        abstract = True

    offering = models.ForeignKey(Offering, related_name="+", on_delete=models.CASCADE)
    attributes = models.JSONField(blank=True, default=dict)

    @property
    def safe_attributes(self) -> dict:
        """
        Get attributes excluding secret attributes, such as username and password.
        """
        secret_attributes = plugins.manager.get_secret_attributes(self.offering.type)
        attributes = self.attributes or {}
        return {
            key: attributes[key]
            for key in attributes.keys()
            if key not in secret_attributes
        }


class ResourceDetailsMixin(
    SafeAttributesMixin,
    CostEstimateMixin,
    core_models.NameMixin,
    core_models.SlugMixin,
    core_models.DescribableMixin,
):
    """
    Mixin combining resource details with cost estimation.

    Provides comprehensive resource details including cost estimation,
    safe attributes, and end date management. Used for resource
    lifecycle management and billing calculations.
    """

    class Meta:
        abstract = True

    end_date = models.DateField(
        null=True,
        blank=True,
        help_text=_(
            "The resource is scheduled for termination on this date, so the day before is the last full day of use."
        ),
    )
    end_date_requested_by = models.ForeignKey[core_models.User](
        on_delete=models.SET_NULL,
        to=core_models.User,
        blank=True,
        null=True,
        related_name="+",
    )
    end_date_updated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_("Timestamp of the last end_date change."),
    )


# Resource.slug is a SlugField (max_length 50). When slug generation is customized
# on the offering (via a slug template or a custom length), the slug is bounded by
# this value to leave room for a uniqueness suffix appended on collisions.
RESOURCE_SLUG_MAX_LENGTH = 40

# Upper bound on how far a {counter} slug template will advance its counter while
# searching for a free slug. Bounded so a pathological offering cannot loop forever;
# beyond it we fall back to suffix-based uniqueness.
MAX_SLUG_COUNTER_ATTEMPTS = 10000

# Once its creation order is executing, a site agent may already be naming a
# backend account after the resource slug; ERRED counts too, since the account
# may exist in part. Pending, canceled and rejected orders leave it free.
SLUG_LOCKING_ORDER_STATES = (OrderStates.EXECUTING, OrderStates.DONE, OrderStates.ERRED)


def slug_locked_q():
    """Resources whose slug only staff may still change."""
    return ~Q(backend_id="") | Q(
        order__type=OrderTypes.CREATE, order__state__in=SLUG_LOCKING_ORDER_STATES
    )


def _renewal_line_discount(plan_component, line) -> dict:
    """The volume discount a renewal line will get on the invoice.

    The invoice discounts renewal items on the allocation (billing_discount;
    the extension carries the new limit and the rest of the current term adds
    nothing), so a discount computed per resource is known here: the percent the
    plan component's formula gives for the new limit, on the line's price,
    rounded as the invoice's discount line is. One aggregated over the
    customer's resources depends on what else the month's invoice holds, so it
    is only flagged as deferred, as the order form does for a new order.
    """
    result = {
        "discount_percent": Decimal("0"),
        "discount_total": Decimal("0"),
        "discount_deferred": False,
    }
    formula = (getattr(plan_component, "discount_formula", "") or "").strip()
    if not formula:
        return result
    if plan_component.discount_aggregation != DiscountAggregations.PER_RESOURCE:
        result["discount_deferred"] = True
        return result
    try:
        percent = plan_component.get_discount_percent(line["new_limit"])
    except common_formula.FormulaError:
        # Billing skips a broken formula too, so there is no discount to defer.
        logger.warning(
            "Volume discount formula of plan component %s failed to evaluate on "
            "%s; the renewal is quoted without it.",
            plan_component.pk,
            line["new_limit"],
        )
        return result
    if percent <= 0:
        return result
    result["discount_percent"] = percent
    result["discount_total"] = quantize_price(
        line["unit_price"] * line["quantity"] * percent / 100
    )
    return result


class Resource(
    PermissionMixin,
    ResourceDetailsMixin,
    core_models.UuidMixin,
    core_models.BackendMixin,
    TimeStampedModel,
    core_mixins.ScopeMixin,
    structure_models.StructureLoggableMixin,
    common_mixins.BackendMetadataMixin,
    core_models.ErrorMessageMixin,
    core_models.LastSyncMixin,
):
    """
    Core marketplace resource model representing provisioned services.

    Represents provisioned services with state management, usage tracking,
    and backend integration. Provides comprehensive resource lifecycle
    management including billing, quotas, and access control.

    Core resource is abstract model, marketplace resource is not abstract,
    therefore we don't need to compromise database query efficiency when
    we are getting a list of all resources.

    While migration from ad-hoc resources to marketplace as single entry point is pending,
    the core resource model may continue to be used in plugins and referenced via
    generic foreign key, and marketplace resource is going to be used as consolidated
    model for synchronization with external plugins.

    Eventually it is expected that core resource model is going to be superseded by
    marketplace resource model as a primary mean.
    """

    id: int
    offering_id: int
    children: models.Manager["Resource"]
    quotas: models.Manager["ComponentQuota"]
    usages: models.Manager["ComponentUsage"]
    endpoints: models.Manager["ResourceAccessEndpoint"]
    get_state_display: Callable[[], str]

    class States(ResourceStates):
        pass

    class Permissions:
        customer_path = "project__customer"
        project_path = "project"
        list_permission = PermissionEnum.LIST_RESOURCES
        # Read paths also let through resources granted read-only one by one
        # (a call manager reading what the call allocated).
        read_only_resource_path = "id"

    class Meta:
        ordering = ["created", "id"]
        unique_together = ("content_type", "object_id")
        indexes = [
            Index(fields=["offering", "state"], name="mp_resource_offering_state_idx"),
            Index(fields=["project", "state"], name="mp_resource_project_state_idx"),
        ]

    @property
    def is_usage_based(self) -> bool:
        """Whether this resource bills anything by usage under its plan."""
        return billing_mode.resolve_for_resource(self).is_usage_based

    @property
    def is_limit_based(self) -> bool:
        """Whether this resource bills anything on limits under its plan."""
        return billing_mode.resolve_for_resource(self).is_limit_based

    state = FSMIntegerField(default=States.CREATING, choices=States.CHOICES)
    project = models.ForeignKey(structure_models.Project, on_delete=models.CASCADE)
    parent = models.ForeignKey["Resource"](
        on_delete=models.SET_NULL,
        to="Resource",
        related_name="children",
        null=True,
        blank=True,
    )
    report = models.JSONField(blank=True, null=True)
    options = models.JSONField(blank=True, null=True)
    current_usages = models.JSONField(
        blank=True,
        default=dict,
        help_text="Dictionary mapping component types to their current usage amounts. "
        "For usage-based and limit-based components, it stores the most recent reported amounts or consumed quotas. "
        "Populated by backend synchronization tasks or explicit usage reports.",
    )
    tracker = cast(FieldInstanceTracker, FieldTracker())
    objects: managers.ResourceManager = managers.ResourceManager()
    # Effective ID is used when resource is provisioned through remote Waldur
    effective_id = models.CharField(max_length=255, blank=True)
    downscaled = models.BooleanField(default=False)
    restrict_member_access = models.BooleanField(default=False)
    paused = models.BooleanField(default=False)
    usage_limit_restriction = models.CharField(
        max_length=10,
        blank=True,
        default="",
        choices=UsageLimitAction.FLAG_CHOICES,
        help_text=(
            "Which restriction (paused or downscaled) was automatically applied "
            "because reported usage reached a component limit. Empty when no such "
            "restriction is active. Used so the automatic lift never clears a "
            "restriction that was set for another reason."
        ),
    )
    usage_limit_resumes_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text=(
            "When the spending limits that restrict the resource reset and the "
            "restriction lifts. Empty when no spending limit restricts the "
            "resource, when a limit-based component's limit does too, or while a "
            "reached total limit holds it: a total never resets, so the "
            "restriction lifts only when that limit is raised or cleared."
        ),
    )
    spending_limits = models.JSONField(
        blank=True,
        default=dict,
        help_text=(
            "Spending limits on usage-based components, per calendar period: "
            '{"token_cost": {"day": 20, "month": 300}}. Never billed; reaching '
            "one applies the offering's action_on_usage_limit."
        ),
    )
    paused_by_grace_period = models.BooleanField(
        default=False,
        help_text=(
            "Waldur paused the resource because its project entered the grace "
            "period after its end date. Lets the pause be lifted when the end "
            "date is extended, without lifting a pause set for another reason."
        ),
    )
    terminated_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text=_(
            "When the resource was terminated. Unlike end_date, which is the "
            "planned date, this is the moment it happened. It stays set during "
            "a restore and is cleared once the resource is OK again, so check "
            "the state before reading it as the end of a live resource. Empty "
            "if the date is not known."
        ),
    )

    NON_LOGGABLE_FIELDS = (
        "modified",
        "backend_metadata",
        "action",
        "report",
        "action_details",
        "plan",
        "object_id",
        "content_type_id",
        "error_message",
        "error_traceback",
        "current_usages",
        "paused_by_grace_period",
        "terminated_at",
    )

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            update_fields = set(update_fields)
            kwargs["update_fields"] = update_fields
        if (
            not self._state.adding
            and self.tracker.has_changed("state")
            and (update_fields is None or "state" in update_fields)
        ):
            self._update_terminated_at(update_fields)
        end_date_changed = not self._state.adding and self.tracker.has_changed(
            "end_date"
        )
        super().save(*args, **kwargs)
        if end_date_changed:
            Resource.objects.filter(pk=self.pk).update(
                end_date_updated_at=timezone.now()
            )

    def _update_terminated_at(self, update_fields: set[str] | None):
        # Done here because the transition is not the only way in:
        # marketplace_remote assigns the state directly.
        if self.state == self.States.OK:
            # Only reaching OK means it came back. A restore in progress may be
            # refused, or fail, and either leaves it as dead as it was.
            terminated_at = None
        elif self.state == self.States.TERMINATED and not self._was_already_dead():
            terminated_at = timezone.now()
        else:
            return

        if terminated_at != self.terminated_at:
            self.terminated_at = terminated_at
            if update_fields is not None:
                update_fields.add("terminated_at")

    def _was_already_dead(self):
        # Coming out of a restore that did not work is not the end of the
        # resource, which ended at a date that may not be known here.
        if self.tracker.previous("state") not in (
            self.States.CREATING,
            self.States.ERRED,
            # Retrying an old Terminate order passes through here too.
            self.States.TERMINATING,
        ):
            return False
        latest_order = self.order_set.order_by("-created").first()
        if self.terminated_at:
            # Only a newer order that ran ends it again: an erred resource does
            # not pass through TERMINATING. An older one is what the date came
            # from. It may still be EXECUTING, as processors save the resource
            # before completing it.
            return not (
                latest_order
                and latest_order.type == OrderTypes.TERMINATE
                and latest_order.state in (OrderStates.EXECUTING, OrderStates.DONE)
                and latest_order.created > self.terminated_at
            )
        return bool(
            latest_order
            and latest_order.type == OrderTypes.RESTORE
            and latest_order.state != OrderStates.DONE
        )

    def generate_slug(self):
        plugin_options = (
            (self.offering.plugin_options or {}) if self.offering_id else {}
        )
        template = plugin_options.get("resource_slug_template")
        if template:
            return self._generate_template_slug(template)
        max_length = plugin_options.get("resource_slug_max_length")
        if max_length:
            return self._generate_name_slug(max_length)
        return super().generate_slug()

    def _generate_name_slug(self, max_length):
        try:
            max_length = int(max_length)
        except (TypeError, ValueError):
            return super().generate_slug()
        max_length = max(1, min(max_length, RESOURCE_SLUG_MAX_LENGTH))
        base_slug = core_models.clean_slug_hyphens(
            slugify(self.name)[:max_length]
        ).strip("-")
        if not base_slug:
            return super().generate_slug()
        return self._ensure_slug_unique(base_slug)

    def _generate_template_slug(self, template):
        context = self._get_slug_context()

        # Templates that embed a {counter}/{counter_padded} get their counter
        # advanced until the rendered slug is unique. This keeps a single, clean
        # counter (e.g. ``proj-32``) instead of letting _ensure_slug_unique append
        # a second one (``proj-2-31``) when the count-based starting counter lands
        # on a slug that already exists (e.g. after resource churn). For non-counter
        # templates there is no counter to advance, so we fall back to the
        # suffix-based uniqueness used elsewhere.
        if "{counter}" in template or "{counter_padded}" in template:
            return self._generate_counter_template_slug(template, context)

        try:
            raw_slug = template.format(**context)
        except (KeyError, ValueError) as e:
            logger.error(
                "Failed to format resource slug template '%s' for offering %s: %s. "
                "Falling back to default slug generation.",
                template,
                self.offering_id,
                e,
            )
            return super().generate_slug()

        base_slug = self._clean_template_slug(raw_slug)
        if not base_slug:
            return super().generate_slug()
        return self._ensure_slug_unique(base_slug)

    def _generate_counter_template_slug(self, template, context):
        counter = self._calculate_slug_counter()
        last_slug = ""
        for _attempt in range(MAX_SLUG_COUNTER_ATTEMPTS):
            local_context = dict(context)
            local_context["counter"] = str(counter)
            local_context["counter_padded"] = f"{counter:03d}"
            try:
                raw_slug = template.format(**local_context)
            except (KeyError, ValueError) as e:
                logger.error(
                    "Failed to format resource slug template '%s' for offering %s: %s. "
                    "Falling back to default slug generation.",
                    template,
                    self.offering_id,
                    e,
                )
                return super().generate_slug()
            base_slug = self._clean_template_slug(raw_slug)
            if not base_slug:
                return super().generate_slug()
            if (
                not Resource.objects.filter(slug=base_slug)
                .exclude(pk=self.pk if self.pk else None)
                .exists()
            ):
                return base_slug
            last_slug = base_slug
            counter += 1
        # Exhausted the counter window — fall back to suffix-based uniqueness so a
        # slug is still produced (degenerate templates with no {counter} variation).
        return self._ensure_slug_unique(last_slug)

    def _clean_template_slug(self, raw_slug):
        return core_models.clean_slug_hyphens(slugify(raw_slug))[
            :RESOURCE_SLUG_MAX_LENGTH
        ].strip("-")

    def _get_slug_context(self):
        now = timezone.now()
        counter = self._calculate_slug_counter()
        return {
            "customer_slug": self.project.customer.slug if self.project_id else "",
            "project_slug": self.project.slug if self.project_id else "",
            "project_name": slugify(self.project.name) if self.project_id else "",
            "offering_slug": self.offering.slug if self.offering_id else "",
            "year": now.strftime("%Y"),
            "month": now.strftime("%m"),
            "counter": str(counter),
            "counter_padded": f"{counter:03d}",
        }

    def _calculate_slug_counter(self):
        existing_count = (
            Resource.objects.filter(project=self.project, offering=self.offering)
            .exclude(pk=self.pk if self.pk else None)
            .count()
        )
        return existing_count + 1

    def _ensure_slug_unique(self, base_slug):
        existing_slugs = Resource.objects.filter(
            slug__startswith=base_slug
        ).values_list("slug", flat=True)

        if base_slug not in existing_slugs:
            return base_slug

        max_num = 1
        for slug in existing_slugs:
            if slug == base_slug:
                continue
            try:
                num = int(slug.split("-")[-1])
                if num > max_num:
                    max_num = num
            except ValueError:
                pass
        return f"{base_slug}-{max_num + 1}"

    @property
    def customer(self) -> structure_models.Customer:
        return self.project.customer

    @transition(
        field=state,
        source=[States.ERRED, States.CREATING, States.UPDATING, States.TERMINATING],
        target=States.OK,
    )
    def set_state_ok(self):
        pass

    @transition(
        field=state,
        source=[States.TERMINATED, States.ERRED],
        target=States.CREATING,
    )
    def set_state_creating(self):
        pass

    @transition(field=state, source="*", target=States.ERRED)
    def set_state_erred(self):
        pass

    @transition(field=state, source="*", target=States.UPDATING)
    def set_state_updating(self):
        pass

    @transition(field=state, source="*", target=States.TERMINATING)
    def set_state_terminating(self):
        pass

    @transition(field=state, source="*", target=States.TERMINATED)
    def set_state_terminated(self):
        pass

    @property
    def backend_uuid(self) -> str | None:
        if self.scope:
            return self.scope.uuid

    @property
    def backend_type(self) -> str | None:
        if self.scope:
            scope_type = self.scope.get_scope_type()
            return scope_type if scope_type else "Marketplace.Resource"

    def get_log_fields(self):
        return (
            "uuid",
            "name",
            "project",
            "offering",
            "created",
            "modified",
            "attributes",
            "cost",
            "plan",
            "limits",
            "get_state_display",
            "backend_metadata",
            "backend_uuid",
            "backend_type",
            "backend_id",
            "effective_id",
            "slug",
        )

    @classmethod
    def get_scope_type(cls):
        return "Marketplace.Resource"

    @classmethod
    def get_url_name(cls):
        return "marketplace-resource"

    def get_homeport_link(self) -> str:
        return core_utils.format_homeport_link(
            "resource-details/{resource_uuid}/",
            resource_uuid=self.uuid.hex,
        )

    @property
    def is_expired(self) -> bool:
        if not self.end_date:
            return False
        return self.end_date <= timezone.localdate()

    def project_grace_days(self) -> int:
        """Days added to the project end date for this resource's offering."""
        configured = self.offering.configured_grace_period_days()
        if configured is None:
            project = self.project
            return project.get_grace_period_days() if project is not None else 0
        return configured

    def resource_grace_days(self) -> int:
        """Days added to this resource's own end date.

        Unset stays 0: a resource end date is a hard stop unless the offering
        names a length.
        """
        configured = self.offering.configured_grace_period_days()
        return 0 if configured is None else configured

    def project_effective_end(self) -> datetime.date | None:
        """When the project clock terminates this resource. None without a project end date."""
        project = self.project
        if project is None or not project.end_date:
            return None
        return project.end_date + datetime.timedelta(days=self.project_grace_days())

    def resource_effective_end(self) -> datetime.date | None:
        """When this resource's own end date terminates it. None without one."""
        if not self.end_date:
            return None
        return self.end_date + datetime.timedelta(days=self.resource_grace_days())

    @staticmethod
    def _grace_window_is_open(raw, days: int, today) -> bool:
        """True on the days after ``raw`` up to and including ``raw + days``."""
        if not raw or days <= 0:
            return False
        return raw < today <= raw + datetime.timedelta(days=days)

    @property
    def effective_end_date(self) -> datetime.date | None:
        """The date this resource is scheduled to terminate.

        The earliest of its own end date and the project end date, each plus
        the grace length the offering resolves. Unset offering grace keeps a
        resource end date as a hard stop and inherits the project grace.
        ``grace_period_days`` 0, and the legacy ``disable_grace_period``, use
        the raw project end date.

        A child resource whose parent offering (rather than its own) sets the
        length terminates with its parent; that edge case is not reflected
        here.
        """
        candidates = [
            day
            for day in (self.resource_effective_end(), self.project_effective_end())
            if day is not None
        ]
        return min(candidates) if candidates else None

    def is_in_grace_period_on(self, today) -> bool:
        """Whether this resource is in its grace window on ``today``.

        Past a raw end date, on or before the effective end. A resource end
        date that terminates sooner closes the window. ``today`` is the date
        the caller is working from, so a daily task uses one date for the
        window and for termination.
        """
        project = self.project
        project_open = self._grace_window_is_open(
            project.end_date if project is not None else None,
            self.project_grace_days(),
            today,
        )
        resource_open = self._grace_window_is_open(
            self.end_date, self.resource_grace_days(), today
        )
        if not (project_open or resource_open):
            return False
        effective = self.effective_end_date
        return bool(effective and today <= effective)

    @property
    def is_in_grace_period(self) -> bool:
        """True while this resource is past a raw end date and still inside the
        grace window its offering resolves. Independent of ``paused``.

        Matches ``Project.is_in_grace_period`` when the offering does not set a
        length. A resource end date that terminates sooner closes the window.
        """
        return self.is_in_grace_period_on(timezone.localdate())

    @property
    def grace_period_end_date(self) -> datetime.date | None:
        """The last day of this resource's grace window, or None when it has none.

        This is the termination date when a positive length pushes it past a raw
        end date. A hard stop, including an explicit 0, has no such day.
        """
        effective = self.effective_end_date
        if effective is None:
            return None
        project = self.project
        project_extends = (
            project is not None
            and project.end_date
            and self.project_grace_days() > 0
            and project.end_date < effective
        )
        resource_extends = (
            self.end_date
            and self.resource_grace_days() > 0
            and self.end_date < effective
        )
        if project_extends or resource_extends:
            return effective
        return None

    def __str__(self):
        if self.name:
            return f"{self.name} ({self.offering.name})"
        if self.scope:
            return f"{self.name} ({self.content_type} / {self.object_id})"

        return f"{self.uuid} ({self.offering.name})"

    # List views load these orders for a whole page at once, as
    # ``prefetched_create_orders`` and ``prefetched_pending_orders`` (see
    # ``ResourceSerializer.eager_load``); both keep the default Order ordering,
    # so their first element is what ``.first()`` would return.

    @property
    def creation_order(self) -> "Order | None":
        prefetched = getattr(self, "prefetched_create_orders", None)
        if prefetched is not None:
            return prefetched[0] if prefetched else None
        return self.order_set.filter(type=OrderTypes.CREATE).first()

    @property
    def order_in_progress(self) -> "Order | None":
        prefetched = getattr(self, "prefetched_pending_orders", None)
        if prefetched is not None:
            return prefetched[0] if prefetched else None
        return self.order_set.filter(state__in=OrderStates.PENDING_STATES).first()

    def get_prepaid_balance(
        self, offering_component: "OfferingComponent", excluded_ids: list | None = None
    ) -> int:
        """
        Calculates the comprehensive remaining prepaid balance for a component.

        This method uses a consistent SUBSCRIPTION-BASED logic for all periodic limits,
        meaning periods are calculated relative to the resource's creation date.

        The behavior for each period is as follows:
        - MONTH: Usage is summed for the current subscription month (e.g., from the
                 15th of one month to the 14th of the next).
        - QUARTERLY: Usage is summed for the current 3-month subscription quarter.
        - ANNUAL: Usage is summed for the current 12-month subscription year.
        - TOTAL: Usage is summed over the entire lifetime of the resource.

        Args:
            offering_component (OfferingComponent): The component object to check.
            excluded_ids (list, optional): A list of ComponentUsage primary keys
                                            to exclude from the sum. This is crucial
                                            for getting the balance *before* an update.

        Returns:
            int: The remaining non-negative prepaid quota. Overage is represented
                 as a balance of 0.
        """
        # 1. Get the initial quota purchased by the customer for the period.
        initial_quota = self.limits.get(offering_component.type, 0)
        if not isinstance(initial_quota, int | float) or initial_quota <= 0:
            return 0

        # 2. Determine the time window for summing up usage based on the limit period.
        now = timezone.now()
        period_start, period_end = None, None
        limit_period = offering_component.limit_period

        # Calculate the time delta from creation to now for all periodic calculations.
        delta = relativedelta(now, self.created)
        total_months_passed = delta.years * 12 + delta.months

        if limit_period == LimitPeriods.MONTH:
            # SUBSCRIPTION-BASED MONTH: The period is relative to the creation day.
            period_start = self.created + relativedelta(months=total_months_passed)
            period_end = (
                period_start + relativedelta(months=1) - relativedelta(microseconds=1)
            )

        elif limit_period == LimitPeriods.QUARTERLY:
            # SUBSCRIPTION-BASED QUARTER: A 3-month period relative to creation.
            num_quarters_passed = total_months_passed // 3
            months_to_add = num_quarters_passed * 3
            period_start = self.created + relativedelta(months=months_to_add)
            period_end = (
                period_start + relativedelta(months=3) - relativedelta(microseconds=1)
            )

        elif limit_period == LimitPeriods.ANNUAL:
            # SUBSCRIPTION-BASED YEAR: A 12-month period relative to creation.
            num_years_passed = total_months_passed // 12
            period_start = self.created + relativedelta(years=num_years_passed)
            period_end = (
                period_start + relativedelta(years=1) - relativedelta(microseconds=1)
            )

        elif limit_period == LimitPeriods.TOTAL:
            # SUBSCRIPTION-BASED LIFETIME: The entire resource duration.
            period_start = self.created
            period_end = self.end_date or now

        else:
            # If limit_period is not set or invalid, there is no balance.
            return 0

        # 3. Sum the total usage reported for this component within the calculated time window.
        usage_query = self.usages.filter(
            component=offering_component,
            date__gte=period_start,
            date__lte=period_end,
        )

        if excluded_ids:
            usage_query = usage_query.exclude(pk__in=excluded_ids)

        usage_aggregation = usage_query.aggregate(total_usage=Sum("usage"))
        total_usage = usage_aggregation.get("total_usage") or 0

        # 4. Calculate the final balance and ensure it's not negative.
        balance = initial_quota - total_usage

        return max(0, int(balance))

    def get_renewal_quote(
        self, extension_months: int, new_limits: dict | None = None
    ) -> dict:
        """
        The terms and priced lines of a prepaid renewal.

        A raised limit applies as soon as the renewal completes, so the rise is
        charged for what is left of the current term, by the day: the monthly
        price x 12 x days / 365, from today to the current end date. The extension
        is charged at the new limits, from the current end date to the new one.

        A renewal that only lowers limits gets no credit for the prepaid current
        term. If the offering's ``renewal_limit_decrease_policy`` is
        ``stretch_paid_term``, what is left of it is spread over the lower
        limits instead, so the paid-up period lasts longer: it ends after ceil(value left / new daily
        cost) days, and the extension starts there. The value is summed over the
        prepaid components, because the resource has one end date for all of them.

        Returns ``lines`` (one per prepaid component and term, each with the total
        its invoice item comes to), ``current_end_date``, ``paid_up_end_date``
        (where the extension starts) and ``new_end_date``.
        """
        # Count from the local date, as the end-date sweeps do: a resource whose
        # end date has passed has no current term left and is extended from today.
        today = timezone.localdate()
        current_end_date = max(self.end_date or today, today)
        remaining_days = (current_end_date - today).days

        components = []
        plan_components = {}
        if self.plan:
            # A component left out of the new limits keeps its limit: read as 0
            # it would look like a lowered limit and stretch the paid-up period.
            final_limits = {**(self.limits or {}), **(new_limits or {})}
            current_limits = self.limits or {}
            plan_components = {
                pc.component.type: pc
                for pc in self.plan.components.all()
                if pc.component is not None
            }
            factors = self.offering.component_factors
            resolved = billing_mode.resolve_plan(self.plan)
            for key, component in self.offering.get_limit_components(self.plan).items():
                effective = resolved.get(key)
                if not (effective.is_prepaid if effective else component.is_prepaid):
                    continue
                plan_component = plan_components.get(key)
                if plan_component is None:
                    continue
                factor = Decimal(str(factors.get(key, 1)))
                components.append(
                    {
                        "component_type": key,
                        "component_name": component.name,
                        "current_limit": Decimal(str(current_limits.get(key, 0)))
                        / factor,
                        "new_limit": Decimal(str(final_limits.get(key, 0))) / factor,
                        "unit_price": plan_component.price,
                        "measured_unit": (
                            effective.measured_unit
                            if effective
                            else component.measured_unit
                        )
                        or "",
                    }
                )

        raised = any(c["new_limit"] > c["current_limit"] for c in components)
        stretches = (self.offering.plugin_options or {}).get(
            "renewal_limit_decrease_policy"
        ) == RenewalLimitDecreasePolicies.STRETCH_PAID_TERM
        paid_up_end_date = current_end_date
        if stretches and not raised and remaining_days > 0:
            # Both sides per month; the 12 / 365 day rate cancels out.
            value_left = sum(
                (c["current_limit"] * c["unit_price"] for c in components),
                Decimal(0),
            )
            new_cost = sum(
                (c["new_limit"] * c["unit_price"] for c in components), Decimal(0)
            )
            if new_cost > 0 and value_left > new_cost:
                paid_up_days = math.ceil(remaining_days * value_left / new_cost)
                paid_up_end_date = current_end_date + datetime.timedelta(
                    days=paid_up_days - remaining_days
                )
        new_end_date = paid_up_end_date + relativedelta(months=extension_months)

        lines = []
        for c in components:
            increase = c["new_limit"] - c["current_limit"]
            if increase > 0 and remaining_days > 0:
                lines.append(
                    {
                        **c,
                        "term": RenewalTerms.CURRENT,
                        "start": today,
                        "end": current_end_date,
                        "quantity": increase * 12 * remaining_days / 365,
                    }
                )
            lines.append(
                {
                    **c,
                    "term": RenewalTerms.EXTENSION,
                    "start": paid_up_end_date,
                    "end": new_end_date,
                    "quantity": c["new_limit"] * extension_months,
                }
            )

        # The quantity is stored on the invoice item to PRICE_DECIMAL_PLACES, and
        # the item's price is rounded up to the cent, so the line is too.
        precision = Decimal(1).scaleb(-common_mixins.PRICE_DECIMAL_PLACES)
        for line in lines:
            line["quantity"] = line["quantity"].quantize(precision)
            line["total"] = quantize_price(line["unit_price"] * line["quantity"])
            line.update(
                _renewal_line_discount(
                    plan_components.get(line["component_type"]), line
                )
            )
        return {
            "lines": lines,
            "discount_total": sum(
                (line["discount_total"] for line in lines), Decimal("0")
            ),
            "current_end_date": current_end_date,
            "paid_up_end_date": paid_up_end_date,
            "new_end_date": new_end_date,
        }

    def get_renewal_lines(
        self, extension_months: int, new_limits: dict | None = None
    ) -> list[dict]:
        """The priced lines of ``get_renewal_quote``."""
        return self.get_renewal_quote(extension_months, new_limits)["lines"]

    def get_renewal_cost(
        self, extension_months: int, new_limits: dict | None = None
    ) -> Decimal:
        """The total of ``get_renewal_lines`` less their volume discounts: what a
        prepaid renewal is charged."""
        return sum(
            (
                line["total"] - line["discount_total"]
                for line in self.get_renewal_lines(extension_months, new_limits)
            ),
            Decimal("0.0"),
        )

    def get_renewal_estimate(
        self, extension_months: int, new_limits: dict | None = None
    ) -> dict:
        """
        Returns a detailed cost breakdown for renewal including prepaid
        subscription components and limit-based component changes.
        """
        components = []
        subscription_total = Decimal("0.0")
        limit_change_total = Decimal("0.0")
        final_limits = {**(self.limits or {}), **(new_limits or {})}

        quote = self.get_renewal_quote(extension_months, new_limits)
        today = timezone.localdate()
        new_end_date = quote["new_end_date"]
        remaining_days = (new_end_date - today).days

        if self.plan:
            # The plan's billing mode can make a builtin component prepaid or
            # limit-based regardless of what is stored on the component, so the
            # two loops below select on the resolved values rather than filtering
            # in SQL.
            resolved = billing_mode.resolve_plan(self.plan)

            # 1. Subscription items (prepaid components), priced exactly as the
            # renewal order is: the rest of the current term for a raised limit,
            # then the extension.
            for line in quote["lines"]:
                if line["term"] == RenewalTerms.CURRENT:
                    period_description = (
                        f"{(line['end'] - line['start']).days} days "
                        f"to {line['end'].isoformat()}"
                    )
                else:
                    period_description = f"{extension_months} months"
                components.append(
                    {
                        "component_type": line["component_type"],
                        "component_name": line["component_name"],
                        "billing_type": "prepaid",
                        "billing_period": None,
                        "term": line["term"],
                        "current_limit": line["current_limit"],
                        "new_limit": line["new_limit"],
                        "unit_price": line["unit_price"],
                        "measured_unit": line["measured_unit"],
                        "period_description": period_description,
                        "period_start": line["start"],
                        "period_end": line["end"],
                        "quantity": line["quantity"],
                        "total": line["total"],
                        "discount_percent": line["discount_percent"],
                        "discount_total": line["discount_total"],
                        "discount_deferred": line["discount_deferred"],
                    }
                )
                subscription_total += line["total"]

            # 2. Limit change items (billing_type='limit', where new_limit > current_limit)
            for plan_component in self.plan.components.all():
                component = plan_component.component
                if not component:
                    continue
                effective = resolved.get(component.type)
                billing_type = (
                    effective.billing_type if effective else component.billing_type
                )
                is_prepaid = effective.is_prepaid if effective else component.is_prepaid
                if billing_type != BillingTypes.LIMIT or is_prepaid:
                    continue

                current_limit = self.limits.get(component.type, 0)
                new_limit = final_limits.get(component.type, 0)
                delta = new_limit - current_limit

                if delta <= 0:
                    continue

                # Skip components with no periodic billing. The plan's mode can
                # impose a period of its own, and the invoice reads it through
                # the resolver, so the estimate has to as well or it quotes a
                # different period than it charges.
                limit_period = (
                    effective.limit_period if effective else component.limit_period
                )
                if not limit_period or limit_period == LimitPeriods.TOTAL:
                    continue

                billing_period_days = {
                    LimitPeriods.MONTH: 30,
                    LimitPeriods.QUARTERLY: 91,
                    LimitPeriods.ANNUAL: 365,
                }.get(limit_period)

                if not billing_period_days:
                    continue

                total = (
                    plan_component.price * delta * remaining_days / billing_period_days
                )

                period_label = {
                    LimitPeriods.MONTH: "mo",
                    LimitPeriods.QUARTERLY: "qtr",
                    LimitPeriods.ANNUAL: "yr",
                }.get(limit_period, limit_period)

                components.append(
                    {
                        "component_type": component.type,
                        "component_name": component.name,
                        "billing_type": "limit",
                        "billing_period": limit_period,
                        "term": None,
                        "current_limit": current_limit,
                        "new_limit": new_limit,
                        "unit_price": plan_component.price,
                        "measured_unit": component.measured_unit or "",
                        "period_description": f"{remaining_days}d / {billing_period_days}d ({period_label})",
                        "period_start": None,
                        "period_end": None,
                        "quantity": None,
                        "total": total,
                        "discount_percent": Decimal("0"),
                        "discount_total": Decimal("0"),
                        "discount_deferred": False,
                    }
                )
                limit_change_total += total

        return {
            "components": components,
            "subscription_total": subscription_total,
            "limit_change_total": limit_change_total,
            "discount_total": quote["discount_total"],
            # Whether a volume discount may still apply on the invoice that the
            # estimate cannot price: one aggregated over the customer's resources.
            "discount_deferred": any(
                line["discount_deferred"] for line in quote["lines"]
            ),
            "total": subscription_total + limit_change_total - quote["discount_total"],
            "remaining_days": remaining_days,
            "paid_up_end_date": quote["paid_up_end_date"],
            "new_end_date": new_end_date,
        }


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
        unique_together = ("offering", "inet")
        ordering = ["inet", "id"]

    def __str__(self):
        return self.offering.name + " | " + str(self.inet)

    def get_log_fields(self):
        return "description", "inet", "offering"


class ResourcePlanPeriod(TimeStampedModel, TimeFramedModel, core_models.UuidMixin):
    """
    Time-framed billing plan tracking for resources.

    Tracks billing plans for specific timeframes during resource lifecycle.
    Allows for plan changes over time and maintains historical billing
    information for accurate cost calculation.
    """

    """
    This model allows to track billing plan for timeframes during resource lifecycle.
    """

    components: models.Manager["ComponentUsage"]

    resource = models.ForeignKey(
        on_delete=models.CASCADE, to=Resource, related_name="+"
    )
    plan = models.ForeignKey(on_delete=models.CASCADE, to=Plan)

    def __str__(self):
        return str(self.resource.name)

    @property
    def current_components(self):
        now = timezone.now()
        return self.components.filter(billing_period=core_utils.month_start(now))


class Order(
    core_models.UuidMixin,
    core_models.BackendMixin,
    core_models.ErrorMessageMixin,
    core_models.SlugMixin,
    CostEstimateMixin,
    structure_models.StructureLoggableMixin,
    SafeAttributesMixin,
    TimeStampedModel,
):
    """
    Order processing model with approval workflow.

    Manages order lifecycle with state transitions, approval workflow,
    and review tracking by consumers and providers. Supports different
    order types and comprehensive order management.
    """

    type = models.PositiveSmallIntegerField(
        choices=OrderTypes.CHOICES, default=OrderTypes.CREATE
    )

    old_plan = models.ForeignKey(
        on_delete=models.CASCADE, to=Plan, related_name="+", null=True, blank=True
    )
    # Snapshotted by init_cost() at creation time, over the same window as
    # `cost`. old_cost_estimate reads this back instead of recomputing live,
    # so the two figures stay comparable no matter how long the order sits
    # before someone looks at it -- see old_cost_estimate's docstring.
    old_cost = models.DecimalField(
        max_digits=22, decimal_places=10, null=True, blank=True
    )
    project = models.ForeignKey(on_delete=models.CASCADE, to=structure_models.Project)
    resource = models.ForeignKey(on_delete=models.CASCADE, to=Resource)
    state = FSMIntegerField(
        default=OrderStates.PENDING_CONSUMER, choices=OrderStates.CHOICES
    )
    output = models.TextField(blank=True)
    output_updated_at = models.DateTimeField(editable=False, null=True, blank=True)
    error_updated_at = models.DateTimeField(editable=False, null=True, blank=True)
    tracker = cast(FieldInstanceTracker, FieldTracker())

    created_by = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=core_models.User,
        related_name="+",
        null=True,
    )
    consumer_reviewed_by = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=core_models.User,
        blank=True,
        null=True,
        related_name="+",
    )
    consumer_reviewed_at = models.DateTimeField(editable=False, null=True, blank=True)
    provider_reviewed_by = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=core_models.User,
        blank=True,
        null=True,
        related_name="+",
    )
    provider_reviewed_at = models.DateTimeField(editable=False, null=True, blank=True)
    callback_url = models.URLField(null=True, blank=True)
    termination_comment = models.CharField(blank=True, null=True, max_length=255)
    completed_at = models.DateTimeField(
        _("completion time"), null=True, blank=True, editable=False
    )
    start_date = models.DateField(
        null=True,
        blank=True,
        help_text=_("Enables delayed processing of resource provisioning order."),
    )
    request_comment = models.CharField(blank=True, null=True, max_length=255)
    attachment = models.FileField(
        upload_to="marketplace_order_attachments",
        blank=True,
        null=True,
        validators=[FileTypeValidator(allowed_types=["application/pdf"])],
    )

    # Provider-to-consumer communication
    provider_message = models.TextField(blank=True, default="")
    provider_message_url = models.URLField(blank=True, default="")
    provider_message_attachment = models.FileField(
        upload_to="marketplace_order_provider_attachments",
        blank=True,
        null=True,
        validators=[FileTypeValidator(allowed_types=["application/pdf"])],
    )

    provider_message_updated_at = models.DateTimeField(
        editable=False, null=True, blank=True
    )

    # Consumer-to-provider response
    consumer_message = models.TextField(blank=True, default="")
    consumer_message_attachment = models.FileField(
        upload_to="marketplace_order_consumer_attachments",
        blank=True,
        null=True,
        validators=[FileTypeValidator(allowed_types=["application/pdf"])],
    )
    consumer_message_updated_at = models.DateTimeField(
        editable=False, null=True, blank=True
    )

    consumer_rejection_comment = models.TextField(blank=True, default="")
    provider_rejection_comment = models.TextField(blank=True, default="")

    placed_automatically = models.BooleanField(
        default=False,
        editable=False,
        help_text=(
            "The order was placed by an automated flow on behalf of the "
            "person in created_by, rather than by that person. Proposal "
            "allocation sets this: the call review authorized the spend and "
            "the accepting call manager is recorded as the consumer "
            "reviewer, while created_by only names who the order is for. "
            "The end-date and cost-policy termination sweeps set it too "
            "when they name the person an allocated resource's creation "
            "order was for, recording the system robot as the consumer "
            "reviewer. Such an order is not announced as a new order, and is "
            "carried "
            "out with system authority, since the person named need hold no "
            "role on the project."
        ),
    )

    auto_approved_by_rule = models.ForeignKey(
        "ProjectOrderAutoApproval",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_orders",
    )
    auto_approved_cost_limit_snapshot = models.DecimalField(
        max_digits=22, decimal_places=10, null=True, blank=True
    )

    get_type_display: Callable[[], str]

    class Permissions:
        customer_path = "project__customer"
        project_path = "project"
        list_permission = PermissionEnum.LIST_ORDERS

    class Meta:
        verbose_name = _("Order")
        ordering = ["created", "id"]
        indexes = [
            Index(fields=["state", "-created"], name="mp_order_state_created_idx"),
            # Media downloads resolve an attachment back to its order by
            # storage path. Partial, because the overwhelming majority of
            # orders carry no attachment.
            Index(
                fields=["attachment"],
                name="mp_order_attachment_idx",
                condition=Q(attachment__isnull=False),
            ),
            Index(
                fields=["provider_message_attachment"],
                name="mp_order_provider_att_idx",
                condition=Q(provider_message_attachment__isnull=False),
            ),
            Index(
                fields=["consumer_message_attachment"],
                name="mp_order_consumer_att_idx",
                condition=Q(consumer_message_attachment__isnull=False),
            ),
        ]

    def _get_cost_dates(self):
        """Return (start_date, end_date) for prepaid duration calculation.

        For orders, end_date comes from the resource or order attributes.
        """
        start_date = self.start_date or timezone.now().date()
        end_date = None
        if self.resource_id and self.resource and self.resource.end_date:
            end_date = self.resource.end_date
        elif self.attributes.get("end_date"):
            try:
                end_date = datetime.date.fromisoformat(self.attributes["end_date"])
            except (ValueError, TypeError):
                pass
        return start_date, end_date

    def init_cost(self):
        super().init_cost()
        if self.plan:
            if self.type == OrderTypes.CREATE:
                self.cost += self.plan.non_prepaid_init_price
            elif self.type == OrderTypes.UPDATE:
                self.cost += self.plan.switch_price
        # Snapshot now, over the same window as `cost` above, rather than
        # leaving old_cost_estimate to recompute it on every future read (see
        # that property's docstring for why that drifted).
        self.old_cost = self._compute_old_cost_estimate()
        # Pre-flight check for UPDATE / plan-switch orders. CREATE orders are
        # validated at Resource.init_cost; here we cover the case where an
        # existing resource is scaled up or moved to a more expensive plan
        # and the increase would push the customer/project/offering over a
        # cost policy limit [HPCMP-484].
        self._validate_update_cost_policies()

    def _validate_update_cost_policies(self):
        if self.pk is not None:
            return
        if self.type != OrderTypes.UPDATE or not self.resource_id:
            return
        if self.cost is None:
            return
        old_cost = self.resource.cost or 0
        delta = self.cost - old_cost
        if delta <= 0:
            return
        signals.resource_creation_validation.send(
            sender=type(self.resource),
            resource=self.resource,
            cost=delta,
        )

    @property
    def fixed_price(self) -> float:
        if self.type == OrderTypes.CREATE:
            return self.plan.fixed_price
        return 0

    def _compute_old_cost_estimate(self) -> Decimal:
        """Price old_limits over the same window `cost` is priced over.

        Renewals use their own pre-extension duration (old subscription
        creation date through old_end_date); a plain limit-change order uses
        today through the resource's real end date, matching _get_cost_dates().
        """
        if "old_limits" not in self.attributes:
            return Decimal(0)
        plan = self.old_plan or self.plan
        if not plan:
            return Decimal(0)

        old_end_date_str = self.attributes.get("old_end_date")
        if old_end_date_str:
            try:
                end_date = datetime.date.fromisoformat(old_end_date_str)
            except (ValueError, TypeError):
                end_date = None
            if end_date and self.resource_id and self.resource:
                start_date = (
                    self.resource.created.date()
                    if hasattr(self.resource.created, "date")
                    else self.resource.created
                )
                return plan.get_estimate(
                    self.attributes["old_limits"], start_date, end_date
                )

        start_date, end_date = self._get_cost_dates()
        return plan.get_estimate(self.attributes["old_limits"], start_date, end_date)

    @property
    def old_cost_estimate(self) -> Decimal:
        """The old-limits estimate, snapshotted by init_cost() at creation.

        Must not recompute live: _compute_old_cost_estimate() prices from
        "today", which keeps advancing on every read while `cost` stays fixed
        from creation -- the shown cost change would grow the longer an order
        sits unread. Orders that predate this field have no snapshot, so they
        fall back to the live computation rather than a wrong zero.
        """
        if self.old_cost is not None:
            return self.old_cost
        return self._compute_old_cost_estimate()

    @property
    def activation_price(self) -> float:
        if self.type == OrderTypes.CREATE:
            return self.plan.non_prepaid_init_price
        elif self.type == OrderTypes.UPDATE:
            return self.plan.switch_price
        return 0

    @classmethod
    def get_url_name(cls):
        return "marketplace-order"

    def generate_slug(self) -> str:
        return generate_slug(
            f"{self.project.customer.slug}-{self.offering.slug}-{timezone.now().date().isoformat()}",
            self.__class__,
        )

    def review_by_consumer(self, user=None):
        self.consumer_reviewed_by = user
        self.consumer_reviewed_at = timezone.now()
        self.save()

    def review_by_provider(self, user=None):
        self.provider_reviewed_by = user
        self.provider_reviewed_at = timezone.now()
        self.save()

    def _set_completed_at_timestamp(self):
        logger.debug("Setting order %s completion time", self)
        self.completed_at = timezone.now()
        self.save()

    @transition(field=state, source=OrderStates.EXECUTING, target=OrderStates.DONE)
    def complete(self):
        self._set_completed_at_timestamp()

    @transition(field=state, source="*", target=OrderStates.CANCELED)
    def cancel(self, termination_comment=None):
        if termination_comment:
            self.termination_comment = termination_comment
        self._set_completed_at_timestamp()

    @transition(
        field=state,
        source=(OrderStates.PENDING_CONSUMER, OrderStates.PENDING_PROVIDER),
        target=OrderStates.REJECTED,
    )
    def reject(self):
        self._set_completed_at_timestamp()

    @transition(field=state, source="*", target=OrderStates.ERRED)
    def fail(self):
        self._set_completed_at_timestamp()

    @transition(
        field=state,
        source=[
            OrderStates.PENDING_CONSUMER,
            OrderStates.PENDING_PROVIDER,
            OrderStates.PENDING_PROJECT,
            OrderStates.PENDING_START_DATE,
            OrderStates.ERRED,
        ],
        target=OrderStates.EXECUTING,
    )
    def set_state_executing(self):
        pass

    @transition(field=state, source="*", target=OrderStates.ERRED)
    def set_state_erred(self):
        pass

    def save(self, *args, **kwargs):
        # Track the latest updates for output and error details explicitly.
        update_fields = kwargs.get("update_fields")
        normalized_update_fields = (
            set(update_fields) if update_fields is not None else None
        )

        output_changed = self.pk and self.tracker.has_changed("output")
        error_message_changed = self.pk and self.tracker.has_changed("error_message")
        error_traceback_changed = self.pk and self.tracker.has_changed(
            "error_traceback"
        )
        provider_message_changed = self.pk and any(
            self.tracker.has_changed(field)
            for field in (
                "provider_message",
                "provider_message_url",
                "provider_message_attachment",
            )
        )
        consumer_message_changed = self.pk and any(
            self.tracker.has_changed(field)
            for field in ("consumer_message", "consumer_message_attachment")
        )
        if output_changed or error_message_changed or error_traceback_changed:
            now = timezone.now()
            if output_changed:
                self.output_updated_at = now
            if error_message_changed or error_traceback_changed:
                self.error_updated_at = now

            if normalized_update_fields is not None:
                if output_changed:
                    normalized_update_fields.add("output")
                    normalized_update_fields.add("output_updated_at")
                if error_message_changed:
                    normalized_update_fields.add("error_message")
                if error_traceback_changed:
                    normalized_update_fields.add("error_traceback")
                if error_message_changed or error_traceback_changed:
                    normalized_update_fields.add("error_updated_at")

        if provider_message_changed or consumer_message_changed:
            now = timezone.now()
            if provider_message_changed:
                self.provider_message_updated_at = now
            if consumer_message_changed:
                self.consumer_message_updated_at = now

            if normalized_update_fields is not None:
                if provider_message_changed:
                    normalized_update_fields.add("provider_message_updated_at")
                if consumer_message_changed:
                    normalized_update_fields.add("consumer_message_updated_at")

        if normalized_update_fields is not None:
            kwargs["update_fields"] = list(normalized_update_fields)

        super().save(*args, **kwargs)

    def get_log_fields(self):
        return (
            "uuid",
            "created",
            "modified",
            "cost",
            "limits",
            "attributes",
            "offering",
            "resource",
            "project",
            "plan",
            "get_state_display",
            "get_type_display",
            "created_by",
            "consumer_reviewed_by",
            "consumer_reviewed_at",
            "provider_reviewed_by",
            "provider_reviewed_at",
            "output_updated_at",
            "error_updated_at",
        )

    def __str__(self):
        return f"UUID: {self.uuid}, type: {self.get_type_display()}, offering: {self.offering}, created_by: {self.created_by}"


class ProjectOrderAutoApproval(
    core_models.UuidMixin,
    TimeStampedModel,
):
    project = models.OneToOneField(
        structure_models.Project,
        on_delete=models.CASCADE,
        related_name="order_auto_approval",
    )
    monthly_cost_limit = models.DecimalField(
        max_digits=22, decimal_places=10, validators=[MinValueValidator(Decimal("0"))]
    )
    enabled = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    modified_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    class Permissions:
        customer_path = "project__customer"
        project_path = "project"

    class Meta:
        verbose_name = _("Project order auto-approval")

    def __str__(self):
        return f"Auto-approval for {self.project} (limit={self.monthly_cost_limit}, enabled={self.enabled})"


class ComponentQuota(TimeStampedModel):
    """
    Resource-level quota management for components.

    Manages quotas for resource components with limit and usage tracking.
    Provides quota enforcement and monitoring for resource consumption.
    """

    resource = models.ForeignKey(
        on_delete=models.CASCADE, to=Resource, related_name="quotas"
    )
    component = models.ForeignKey(
        on_delete=models.CASCADE,
        to=OfferingComponent,
    )
    limit = models.DecimalField(default=-1, decimal_places=2, max_digits=20)
    usage = models.DecimalField(default=0, decimal_places=2, max_digits=20)

    class Meta:
        unique_together = ("resource", "component")

    def __str__(self):
        return f"resource: {self.resource.name}, component: {self.component.name}"


def usage_reporter_scope_ids(user):
    """Ids of the service providers and of the offerings the user may report usage for."""
    permission = PermissionEnum.SET_RESOURCE_USAGE
    provider_ids = get_scope_ids(
        user,
        ContentType.objects.get_for_model(ServiceProvider),
        permission=permission,
    )
    offering_ids = managers.get_connected_offerings_by_permission(user, permission)
    return provider_ids, offering_ids


def filter_by_usage_reporter_permission(user, prefix):
    """Usage rows of offerings the user may report usage for.

    Organization roles already see these through customer_path. This adds the
    provider-side roles held elsewhere: an offering manager on the offering, a
    service provider manager on the ServiceProvider. Either can write usage
    for the offering, so either may read it back. Matched on the permission
    itself, as has_permission does; staff and global support never reach this.
    """
    provider_ids, offering_ids = usage_reporter_scope_ids(user)
    return Q(**{f"{prefix}offering__customer__serviceprovider__in": provider_ids}) | Q(
        **{f"{prefix}offering__in": offering_ids}
    )


class ComponentUsage(
    TimeStampedModel,
    core_models.DescribableMixin,
    core_models.BackendMixin,
    core_models.UuidMixin,
    LoggableMixin,
):
    """
    Detailed usage tracking for resource components.

    Tracks component usage with billing period and plan period associations.
    Each row carries a missing-usage policy telling Waldur what to record for
    the following billing period if the provider reports nothing.
    """

    resource = models.ForeignKey(
        on_delete=models.CASCADE, to=Resource, related_name="usages"
    )
    component = models.ForeignKey(
        on_delete=models.CASCADE,
        to=OfferingComponent,
    )
    usage = models.DecimalField(default=0, decimal_places=2, max_digits=20)
    date = models.DateTimeField()
    plan_period = models.ForeignKey["ResourcePlanPeriod"](
        on_delete=models.CASCADE,
        to="ResourcePlanPeriod",
        related_name="components",
        null=True,
    )
    billing_period = models.DateField()
    missing_usage_policy = models.CharField(
        max_length=10,
        choices=MissingUsagePolicies.CHOICES,
        default=MissingUsagePolicies.NONE,
        help_text="What to record when no usage is reported for the following billing period.",
    )
    modified_by = models.ForeignKey[User](
        to=User, related_name="+", blank=True, null=True, on_delete=models.SET_NULL
    )

    tracker = cast(FieldInstanceTracker, FieldTracker())

    class Permissions:
        customer_path = ["resource__project__customer", "resource__offering__customer"]
        project_path = "resource__project"
        read_only_resource_path = "resource"

        @staticmethod
        def build_query(user):
            return filter_by_usage_reporter_permission(user, "resource__")

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["resource", "component", "plan_period", "billing_period"],
                name="unique_with_optional",
            ),
            UniqueConstraint(
                fields=["resource", "component", "billing_period"],
                condition=models.Q(plan_period=None),
                name="unique_without_optional",
            ),
        ]
        indexes = [
            Index(fields=["resource", "-date"], name="mp_compusage_resource_date_idx"),
        ]

    def __str__(self):
        return f"resource: {self.resource.name}, component: {self.component.name}"

    def get_log_fields(self):
        return ("uuid", "description", "usage", "date", "resource", "component")


class ComponentDailyUsage(TimeStampedModel):
    """Usage of a usage-based component on one UTC date.

    Written when a provider reports usage per day. For a month that has daily
    amounts, the month's ``ComponentUsage`` rows are their sum per plan period,
    so invoicing reads the same rows as for a monthly report. Day and week
    spending limits are measured here (see ``marketplace/daily_usage.py``).
    """

    resource = models.ForeignKey(
        on_delete=models.CASCADE, to=Resource, related_name="daily_usages"
    )
    component = models.ForeignKey(on_delete=models.CASCADE, to=OfferingComponent)
    date = models.DateField()
    usage = models.DecimalField(default=0, decimal_places=2, max_digits=20)
    modified_by = models.ForeignKey[User](
        to=User, related_name="+", blank=True, null=True, on_delete=models.SET_NULL
    )

    tracker = cast(FieldInstanceTracker, FieldTracker())

    class Permissions:
        customer_path = ["resource__project__customer", "resource__offering__customer"]
        project_path = "resource__project"

        @staticmethod
        def build_query(user):
            return filter_by_usage_reporter_permission(user, "resource__")

    class Meta:
        ordering = ["date", "id"]
        constraints = [
            UniqueConstraint(
                fields=["resource", "component", "date"],
                name="mp_component_daily_usage_unique",
            ),
        ]

    def __str__(self):
        return f"resource: {self.resource.name}, component: {self.component.name}, date: {self.date}"


class ComponentUsagePollRecord(models.Model):
    """Tracks the latest usage poll state per resource+component for staff debugging.

    One row per (resource, component) — upserted on each poll.
    Replaces Django cache for last_poll_time tracking and provides
    staff observability into usage-based billing accumulation.
    """

    resource = models.ForeignKey(
        Resource, on_delete=models.CASCADE, related_name="usage_poll_records"
    )
    component = models.ForeignKey(OfferingComponent, on_delete=models.CASCADE)
    last_poll_time = models.DateTimeField(
        help_text="When this resource+component was last polled."
    )
    raw_usage = models.DecimalField(
        max_digits=20,
        decimal_places=2,
        help_text="Raw value from the backend API at last poll.",
    )
    elapsed_hours = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Hours since previous poll (capped at 24h).",
    )
    increment = models.DecimalField(
        max_digits=20,
        decimal_places=2,
        help_text="raw_usage × elapsed_hours added to the running total.",
    )
    accumulated_total = models.DecimalField(
        max_digits=20,
        decimal_places=2,
        help_text="Running total for the current billing period.",
    )
    billing_period = models.DateField(help_text="Month this accumulation belongs to.")

    class Meta:
        unique_together = ("resource", "component")

    def __str__(self):
        return (
            f"{self.resource.name} / {self.component.type}: "
            f"last_poll={self.last_poll_time}, total={self.accumulated_total}"
        )


class ComponentUserUsage(
    TimeStampedModel,
    core_models.DescribableMixin,
    core_models.BackendMixin,
    core_models.UuidMixin,
    LoggableMixin,
):
    """
    Per-user component usage tracking.

    Tracks component usage on a per-user basis for resources.
    Provides user-specific consumption data for detailed billing
    and usage analysis.
    """

    """
    This model represents an amount of a component consumed by a user.
    """

    user = models.ForeignKey["OfferingUser"](
        to="OfferingUser", on_delete=models.CASCADE, blank=True, null=True
    )
    username = models.CharField(max_length=100)
    component_usage = models.ForeignKey(ComponentUsage, on_delete=models.CASCADE)
    usage = models.DecimalField(default=0, decimal_places=2, max_digits=20)

    class Permissions:
        customer_path = [
            "component_usage__resource__project__customer",
            "component_usage__resource__offering__customer",
        ]
        project_path = "component_usage__resource__project"

        @staticmethod
        def build_query(user):
            return filter_by_usage_reporter_permission(
                user, "component_usage__resource__"
            )

    class Meta:
        unique_together = ("username", "component_usage")


class ComponentUserUsageLimit(
    TimeStampedModel,
    core_models.UuidMixin,
    LoggableMixin,
):
    """
    Per-user usage limits for components.

    Defines usage limits for individual users on specific components.
    Provides granular control over user consumption and resource access.
    """

    resource = models.ForeignKey(on_delete=models.CASCADE, to=Resource)
    component = models.ForeignKey(
        on_delete=models.CASCADE,
        to=OfferingComponent,
    )
    user = models.ForeignKey["OfferingUser"](
        to="OfferingUser", on_delete=models.CASCADE, null=False
    )
    limit = models.DecimalField(default=0, decimal_places=2, max_digits=20)

    class Meta:
        unique_together = ("resource", "component", "user")

    class Permissions:
        customer_path = ["resource__project__customer", "resource__offering__customer"]
        project_path = "resource__project"


class ComponentUsageMonthly(models.Model):
    """
    Denormalized reporting table summarizing component usage and limits per month.
    """

    component = models.ForeignKey(
        "OfferingComponent", on_delete=models.CASCADE, related_name="monthly_summaries"
    )
    billing_period = models.DateField(
        help_text="Always the first day of the month (e.g., 2023-10-01)"
    )

    # Pre-calculated aggregations
    total_consumed = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    total_allocated = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    usage_percent = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )

    class Meta:
        ordering = ["-billing_period", "id"]
        unique_together = ("component", "billing_period")
        indexes = [
            models.Index(fields=["billing_period", "component"]),
        ]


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


class BaseAccount(
    TimeStampedModel,
    core_models.UuidMixin,
    common_mixins.BackendMetadataMixin,
    LoggableMixin,
):
    """
    A login/POSIX account held by a Waldur user within one namespace.

    Subclasses supply the namespace: :class:`OfferingUser` scopes the account to a
    single offering, :class:`ServiceProviderAccount` to a whole service provider. The
    provider scope exists for the shared-directory topology, where one LDAP tree
    fronts several offerings and the same person must resolve to one username, one
    UID and one home directory everywhere.

    Everything that describes the *account* lives here. What stays on the subclass
    is the scope FK — and, on OfferingUser, the per-service facts (terms-of-service
    consent, checklists, restriction) that are deliberately not shared.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    username = models.CharField(max_length=100, blank=True, null=True)
    is_restricted = models.BooleanField(
        default=False,
        help_text=_("Signal to service if the user account is restricted or not"),
    )
    state = FSMIntegerField(
        default=OfferingUserStates.CREATION_REQUESTED,
        choices=OfferingUserStates.CHOICES,
    )
    runtime_state = models.CharField(
        max_length=50,
        default=OfferingUserRuntimeStates.ACTIVE,
        choices=OfferingUserRuntimeStates.CHOICES,
        help_text=_(
            "Operational/access state of the user account. "
            "Separate from lifecycle state; can be set by the service provider at any time."
        ),
    )
    service_provider_comment = models.TextField(
        blank=True,
        help_text=_(
            "Additional comment for pending states like validation or account linking"
        ),
    )
    service_provider_comment_url = models.URLField(
        blank=True,
        help_text=_(
            "URL link for additional information or actions related to service provider comment"
        ),
    )

    class Meta:
        abstract = True
        ordering = ["username", "id"]

    # The comment explains a pending state; it no longer applies once the account is OK.
    SERVICE_PROVIDER_COMMENT_FIELDS = (
        "service_provider_comment",
        "service_provider_comment_url",
    )

    def _clear_service_provider_comment(self):
        self.service_provider_comment = ""
        self.service_provider_comment_url = ""

    @transition(
        field=state,
        source=[
            OfferingUserStates.CREATION_REQUESTED,
            OfferingUserStates.ERROR_CREATING,
        ],
        target=OfferingUserStates.CREATING,
    )
    def begin_creating(self):
        pass

    @transition(
        field=state,
        source=[
            OfferingUserStates.CREATION_REQUESTED,
            OfferingUserStates.CREATING,
            OfferingUserStates.PENDING_ACCOUNT_LINKING,
            OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
            OfferingUserStates.ERROR_CREATING,
            OfferingUserStates.ERROR_DELETING,
            OfferingUserStates.DELETION_REQUESTED,
            OfferingUserStates.DELETING,
        ],
        target=OfferingUserStates.OK,
    )
    def set_ok(self):
        self._clear_service_provider_comment()

    @transition(
        field=state,
        source=[
            OfferingUserStates.CREATING,
            OfferingUserStates.ERROR_CREATING,
            OfferingUserStates.PENDING_ACCOUNT_LINKING,
        ],
        target=OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
    )
    def set_pending_additional_validation(self, comment=None, comment_url=None):
        if comment is not None:
            self.service_provider_comment = comment
        if comment_url is not None:
            self.service_provider_comment_url = comment_url

    @transition(
        field=state,
        source=[
            OfferingUserStates.CREATING,
            OfferingUserStates.ERROR_CREATING,
            OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
        ],
        target=OfferingUserStates.PENDING_ACCOUNT_LINKING,
    )
    def set_pending_account_linking(self, comment=None, comment_url=None):
        if comment is not None:
            self.service_provider_comment = comment
        if comment_url is not None:
            self.service_provider_comment_url = comment_url

    @transition(
        field=state,
        source=[
            OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
            OfferingUserStates.PENDING_ACCOUNT_LINKING,
        ],
        target=OfferingUserStates.OK,
    )
    def set_validation_complete(self):
        self._clear_service_provider_comment()

    @transition(
        field=state,
        source=[
            OfferingUserStates.OK,
            OfferingUserStates.CREATING,
            OfferingUserStates.PENDING_ACCOUNT_LINKING,
            OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
            OfferingUserStates.ERROR_CREATING,
        ],
        target=OfferingUserStates.DELETION_REQUESTED,
    )
    def request_deletion(self):
        pass

    @transition(
        field=state,
        source=[
            OfferingUserStates.DELETION_REQUESTED,
            OfferingUserStates.ERROR_DELETING,
        ],
        target=OfferingUserStates.DELETING,
    )
    def set_deleting(self):
        pass

    @transition(
        field=state,
        source=[
            OfferingUserStates.CREATION_REQUESTED,
            OfferingUserStates.DELETING,
        ],
        target=OfferingUserStates.DELETED,
    )
    def set_deleted(self):
        pass

    @transition(
        field=state,
        source=list(OfferingUserStates.DELETION_FLOW_STATES),
        target=OfferingUserStates.OK,
    )
    def restore(self):
        """A departed member is back: the account is live again under its old name.

        Distinct from ``set_ok`` in accepting DELETED as a source. A provider that
        parks a departing account (disables the directory entry, keeps uid and
        username) re-enables it when the account is presented live again, so the
        record must be able to come back from DELETED rather than asking for a
        brand-new account under a new name.
        """
        self._clear_service_provider_comment()

    @transition(
        field=state,
        source=[
            OfferingUserStates.CREATION_REQUESTED,
            OfferingUserStates.CREATING,
            OfferingUserStates.PENDING_ACCOUNT_LINKING,
            OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
        ],
        target=OfferingUserStates.ERROR_CREATING,
    )
    def set_error_creating(self):
        pass

    @transition(
        field=state,
        source=[OfferingUserStates.DELETION_REQUESTED, OfferingUserStates.DELETING],
        target=OfferingUserStates.ERROR_DELETING,
    )
    def set_error_deleting(self):
        pass

    @transition(field=state, source="*", target=OfferingUserStates.ERROR_CREATING)
    def set_error(self):
        """Legacy method for backward compatibility - defaults to creation error."""
        pass

    def save(self, *args, **kwargs):
        # Set state to OK when username is known at creation time or when changed
        # This is triggered by:
        # 1. Creation with username (not self.pk)
        # 2. Direct username field updates (self.tracker.has_changed("username"))
        # 3. Signal handlers that call save() without update_fields (e.g., FreeIPA profile creation)
        if (
            self.username
            and self.state
            in (
                OfferingUserStates.CREATION_REQUESTED,
                OfferingUserStates.CREATING,
                OfferingUserStates.PENDING_ACCOUNT_LINKING,
                OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
                OfferingUserStates.ERROR_CREATING,
            )
            and (self.tracker.has_changed("username") or not self.pk)
        ):
            self.set_ok()
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = {*kwargs["update_fields"], "state"}
        # Moving to OK clears the comment in memory; persist that even when
        # the caller only listed "state".
        update_fields = kwargs.get("update_fields")
        if (
            update_fields is not None
            and "state" in update_fields
            and self.state == OfferingUserStates.OK
            and self.tracker.has_changed("state")
        ):
            kwargs["update_fields"] = {
                *update_fields,
                *(
                    field
                    for field in self.SERVICE_PROVIDER_COMMENT_FIELDS
                    if self.tracker.has_changed(field)
                ),
            }
        super().save(*args, **kwargs)

    def get_log_fields(self):
        return (
            "user",
            "username",
            "is_restricted",
            "get_state_display",
            "runtime_state",
            "service_provider_comment",
            "service_provider_comment_url",
        )


class ServiceProviderAccount(BaseAccount):
    """
    One account per user per service provider, for providers running a shared directory.

    An offering resolves to a provider account when its scope resolves to
    ``provider`` (see :meth:`Offering.resolve_account_scope`). Every
    :class:`OfferingUser` of that provider then points here and reads its username
    and POSIX attributes through, so the provider's directory sees one entry per
    person however many of its offerings they use.

    The provider scope is the same one :class:`PosixIdPool` already uses by default,
    so a provider account and its UID/GID come from the same boundary.
    """

    service_provider = models.ForeignKey(
        ServiceProvider, on_delete=models.CASCADE, related_name="provider_accounts"
    )

    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(
            fields=[
                "username",
                "state",
                "runtime_state",
                "is_restricted",
                "service_provider_comment",
                "service_provider_comment_url",
                # Tracked so a POSIX identity change fires the update event: the
                # payload carries uidnumber/primarygroup, and a directory writer
                # that never hears about them is the whole point missed.
                "backend_metadata",
            ]
        ),
    )

    class Meta(BaseAccount.Meta):
        abstract = False
        verbose_name = _("Service provider account")
        unique_together = ("service_provider", "user")
        indexes = [
            Index(
                fields=["service_provider", "user"],
                name="mp_spaccount_provider_user_idx",
            ),
        ]
        constraints = [
            # One name per directory: two people at the same provider must never
            # share a username. Unnamed accounts (still awaiting one) are exempt.
            UniqueConstraint(
                fields=["service_provider", "username"],
                condition=Q(username__isnull=False) & ~Q(username=""),
                name="marketplace_spaccount_unique_username",
            ),
        ]

    @classmethod
    def get_url_name(cls):
        return "marketplace-service-provider-account"

    def get_log_fields(self):
        return ("service_provider", *super().get_log_fields())

    def __str__(self) -> str:
        return f"{self.service_provider}: {self.username}"


class OfferingUser(BaseAccount):
    """
    User accounts within offerings.

    Manages user accounts with username mapping and restriction flags.
    Provides user management functionality for offering-specific
    access control and account management.

    When ``service_provider_account`` is set the account is owned at provider level:
    ``username`` and ``backend_metadata`` are projections of that row, kept as
    columns so existing querysets, filters and ordering keep working, and written
    only through the parent. ``is_restricted`` and the consent/checklist records
    stay per offering — they are facts about a service, not about an account.
    """

    offering = models.ForeignKey(Offering, on_delete=models.CASCADE)
    service_provider_account = models.ForeignKey(
        ServiceProviderAccount,
        # RESTRICT, not PROTECT: both models hang off User with CASCADE, so
        # deleting a user collects the provider account and its offering
        # accounts in one pass. PROTECT refuses that even though the
        # referencing rows are themselves being deleted; RESTRICT allows it
        # while still refusing a direct delete that would orphan a live one,
        # which is the ordering guarantee this FK exists for.
        on_delete=models.RESTRICT,
        null=True,
        blank=True,
        related_name="offering_users",
        help_text=_(
            "Provider-level account backing this one. When set, the username and "
            "POSIX attributes are owned there and must not be written here."
        ),
    )
    # The password the site agent created the user's account with at the backend
    # (e.g. an Open WebUI chat account), Fernet-encrypted. Only the user reveals
    # it. It is the *initial* password: a change the user makes at the backend
    # never reaches Waldur, so after one it no longer works. Wiped on deletion
    # and on a username change (_initial_password_is_stale). db_default keeps the
    # default in Postgres, so an insert that does not name the column (a pod still
    # on the old code during a rolling deploy, or raw SQL) still gets ''.
    initial_password_ciphertext = core_fields.CiphertextField(
        blank=True, default="", db_default=""
    )

    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(
            fields=[
                "username",
                "state",
                "runtime_state",
                "is_restricted",
                "service_provider_comment",
                "service_provider_comment_url",
            ]
        ),
    )

    class Meta(BaseAccount.Meta):
        abstract = False
        unique_together = ("offering", "user")
        indexes = [
            Index(fields=["offering", "user"], name="mp_offeringuser_offer_user_idx"),
        ]

    @property
    def is_provider_backed(self) -> bool:
        """Whether the account is owned by a ServiceProviderAccount rather than here."""
        return self.service_provider_account_id is not None

    def pull_from_provider_account(self) -> bool:
        """Copy the provider account's **identity** down onto this row.

        Only ``username`` and ``backend_metadata`` are delegated: they describe the
        person's account at the provider, and the columns here are a cache of them
        so querysets, the ordering and ``OfferingUserFilter`` (which searches
        ``backend_metadata__uidnumber``) keep working.

        ``state``, ``runtime_state`` and ``is_restricted`` are deliberately NOT
        delegated. They describe *this association* -- whether the user still holds
        this offering, and whether they are restricted on it -- and the provider
        account's own release works by counting offering accounts that are still
        live. Delegating ``state`` makes that count constant and the two-stage
        deletion impossible.

        Returns whether anything changed, so callers can skip a pointless save.
        """
        parent = self.service_provider_account
        if parent is None:
            return False
        changed = False
        if self.username != parent.username:
            self.username = parent.username
            changed = True
        if self.backend_metadata != parent.backend_metadata:
            self.backend_metadata = dict(parent.backend_metadata or {})
            changed = True
        return changed

    def save(self, *args, **kwargs):
        """Refuse a delegated write on a backed account.

        The serializer refuses one on the API path, but several older paths set
        ``username`` straight on the model — ``set_offerings_username``,
        ``refresh_offering_usernames``, the FreeIPA and identity-claim signal
        handlers, and the remote-sync task. This used to re-sync them silently,
        which stopped the divergence but left the caller believing a write had
        landed: the remote sync rewrote a username every hour and had it
        reverted every hour, logging nothing.

        A caller's own write is told apart from a legitimate one by comparing
        against the parent rather than by inspecting the caller. Every path that
        is allowed to touch these columns — ``propagate_provider_account``,
        adoption, the provider-aware creator — calls
        ``pull_from_provider_account()`` first, so the values already match and
        nothing here fires. A path that assigned its own value does not match,
        and that is exactly the case worth refusing.

        On insert there is nothing to refuse: a new backed row simply takes the
        parent's values, which is how the creator builds one.
        """
        if self.service_provider_account_id:
            if self._state.adding:
                self.pull_from_provider_account()
            else:
                self._refuse_delegated_write()
        if self._initial_password_is_stale():
            self.initial_password_ciphertext = ""
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = {
                    *kwargs["update_fields"],
                    "initial_password_ciphertext",
                }
        return super().save(*args, **kwargs)

    def _initial_password_is_stale(self) -> bool:
        """Whether the stored initial password no longer opens the account it was for.

        It belongs to the backend account the agent created: once the account is
        gone (DELETED) or replaced (a set username changed, or was removed), the
        password is wiped. The agent stores the new account's password on its
        next pass. A first username wipes nothing, and DELETION_REQUESTED and
        DELETING keep it, since both can still go back to OK.

        Decided from the tracked state and username, not from the value held in
        memory: an instance loaded before the agent stored a password still
        wipes the stored one.
        """
        if not self.pk:
            return False
        deleted = (
            self.tracker.has_changed("state")
            and self.state == OfferingUserStates.DELETED
        )
        renamed = self.tracker.has_changed("username") and bool(
            self.tracker.previous("username")
        )
        return deleted or renamed

    def _refuse_delegated_write(self):
        parent = self.service_provider_account
        diverged = [
            field
            for field in ("username", "backend_metadata")
            if getattr(self, field) != getattr(parent, field)
        ]
        if diverged:
            raise ValidationError(
                f"{', '.join(sorted(diverged))} on offering account {self.pk} "
                f"{'is' if len(diverged) == 1 else 'are'} owned by service "
                f"provider account {parent.uuid.hex}. Change it there and let it "
                f"propagate; writing it here would be undone."
            )

    def get_log_fields(self):
        return ("offering", *super().get_log_fields())

    def __str__(self) -> str:
        return f"{self.offering.name}: {self.username}"


class OfferingUserGroup(TimeStampedModel, common_mixins.BackendMetadataMixin):
    """
    User groups for offerings.

    Provides user group functionality for offerings with project
    associations. Used for managing group-based access control
    and permissions within offerings.
    """

    projects = models.ManyToManyField(structure_models.Project, blank=True)
    offering = models.ForeignKey(Offering, on_delete=models.CASCADE)

    def __str__(self):
        return "Offering user group for %s" % self.offering


class OfferingRoleGroup(TimeStampedModel, common_mixins.BackendMetadataMixin):
    """
    Per-(offering, scope, role) groups materialised in glauth output.

    Each row corresponds to one LDAP group exposed by the offering's
    glauth integration. The scope is a Resource or a ResourceProject;
    the role is an offering-custom Role. ``backend_metadata`` carries
    the allocated ``gid`` and the cached rendered ``name`` so renames
    of role/resource don't break already-published TOML.

    Rows are created lazily on first matching UserRole assignment and
    purged when the scope is deleted. Distinct from OfferingUserGroup
    (project-mapped, gid-only naming) — the two coexist.
    """

    offering = models.ForeignKey(
        Offering, on_delete=models.CASCADE, related_name="role_groups"
    )
    content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, related_name="+"
    )
    object_id = models.PositiveIntegerField()
    scope = GenericForeignKey("content_type", "object_id")
    role = models.ForeignKey(
        "permissions.Role", on_delete=models.CASCADE, related_name="+"
    )

    class Meta:
        unique_together = ("offering", "content_type", "object_id", "role")
        indexes = [models.Index(fields=["content_type", "object_id"])]

    def __str__(self):
        return f"Offering role group {self.role.name} on {self.scope} ({self.offering})"


class PosixIdPool(
    core_models.UuidMixin,
    core_models.DescribableMixin,
    TimeStampedModel,
):
    """
    POSIX UID/GID pool for a service provider (or a single offering override).

    A provider is one POSIX namespace: by default a single pool attached to the
    ServiceProvider supplies every UID and GID the provider hands out. An
    optional per-offering pool overrides the provider default for that offering
    (see :meth:`PosixIdPool.resolve`).

    Each pool carries two independent numeric namespaces — UID and GID — each
    with its own ``[min, max]`` bounds and a ``next`` high-water mark. A UID and
    a GID may legally share a number, so the two namespaces are never compared
    to each other; provider-wide non-overlap is enforced per namespace.

    Values are recorded in :class:`PosixIdentity`; consumers keep a projection of
    the allocated value in their ``backend_metadata`` so the GLAuth rendering and
    site-agent contracts stay unchanged.
    """

    MIN_ID = 1000
    MAX_ID = 2**32 - 2

    service_provider = models.OneToOneField(
        ServiceProvider,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="posix_pool",
    )
    offering = models.OneToOneField(
        Offering,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="posix_pool",
    )
    # Each namespace (UID, GID) is optional but all-or-nothing: a pool may manage
    # UIDs only, GIDs only, or both. Managing only GIDs supports offerings whose
    # UIDs come from an external identity source (e.g. an OIDC claim) while their
    # project/role group GIDs are still allocated by Waldur.
    min_uid = models.BigIntegerField(null=True, blank=True)
    max_uid = models.BigIntegerField(null=True, blank=True)
    next_uid = models.BigIntegerField(null=True, blank=True)
    min_gid = models.BigIntegerField(null=True, blank=True)
    max_gid = models.BigIntegerField(null=True, blank=True)
    next_gid = models.BigIntegerField(null=True, blank=True)
    # Optional range reserved for provider project groups, so their GIDs do not
    # mix with users' primary GIDs. Values are still GIDs: they are recorded in
    # PosixIdentity.gid and must not overlap any GID range of the provider.
    # Without it, project groups draw from the GID range.
    min_group_gid = models.BigIntegerField(null=True, blank=True)
    max_group_gid = models.BigIntegerField(null=True, blank=True)
    next_group_gid = models.BigIntegerField(null=True, blank=True)

    class Meta:
        verbose_name = _("POSIX ID pool")
        verbose_name_plural = _("POSIX ID pools")
        constraints = [
            models.CheckConstraint(
                name="marketplace_posixidpool_exactly_one_scope",
                condition=(
                    Q(service_provider__isnull=False, offering__isnull=True)
                    | Q(service_provider__isnull=True, offering__isnull=False)
                ),
            ),
            # A namespace's three columns are all set or all null (all-or-nothing).
            models.CheckConstraint(
                name="marketplace_posixidpool_uid_all_or_nothing",
                condition=(
                    Q(min_uid__isnull=True, max_uid__isnull=True, next_uid__isnull=True)
                    | Q(
                        min_uid__isnull=False,
                        max_uid__isnull=False,
                        next_uid__isnull=False,
                    )
                ),
            ),
            models.CheckConstraint(
                name="marketplace_posixidpool_gid_all_or_nothing",
                condition=(
                    Q(min_gid__isnull=True, max_gid__isnull=True, next_gid__isnull=True)
                    | Q(
                        min_gid__isnull=False,
                        max_gid__isnull=False,
                        next_gid__isnull=False,
                    )
                ),
            ),
            models.CheckConstraint(
                name="marketplace_posixidpool_group_gid_all_or_nothing",
                condition=(
                    Q(
                        min_group_gid__isnull=True,
                        max_group_gid__isnull=True,
                        next_group_gid__isnull=True,
                    )
                    | Q(
                        min_group_gid__isnull=False,
                        max_group_gid__isnull=False,
                        next_group_gid__isnull=False,
                    )
                ),
            ),
            # At least one namespace must be managed.
            models.CheckConstraint(
                name="marketplace_posixidpool_at_least_one_namespace",
                condition=Q(min_uid__isnull=False) | Q(min_gid__isnull=False),
            ),
            # Bounds are only enforced for a managed namespace; the comparisons
            # evaluate to NULL (i.e. satisfied) when its columns are null.
            models.CheckConstraint(
                name="marketplace_posixidpool_uid_bounds",
                condition=Q(min_uid__gte=1000)
                & Q(min_uid__lte=models.F("max_uid"))
                & Q(max_uid__lte=2**32 - 2)
                & Q(next_uid__gte=models.F("min_uid"))
                & Q(next_uid__lte=models.F("max_uid") + 1),
            ),
            models.CheckConstraint(
                name="marketplace_posixidpool_gid_bounds",
                condition=Q(min_gid__gte=1000)
                & Q(min_gid__lte=models.F("max_gid"))
                & Q(max_gid__lte=2**32 - 2)
                & Q(next_gid__gte=models.F("min_gid"))
                & Q(next_gid__lte=models.F("max_gid") + 1),
            ),
            models.CheckConstraint(
                name="marketplace_posixidpool_group_gid_bounds",
                condition=Q(min_group_gid__gte=1000)
                & Q(min_group_gid__lte=models.F("max_group_gid"))
                & Q(max_group_gid__lte=2**32 - 2)
                & Q(next_group_gid__gte=models.F("min_group_gid"))
                & Q(next_group_gid__lte=models.F("max_group_gid") + 1),
            ),
        ]

    def __str__(self):
        scope = self.service_provider if self.service_provider_id else self.offering
        parts = []
        if self.min_uid is not None:
            parts.append(f"uid {self.min_uid}-{self.max_uid}")
        if self.min_gid is not None:
            parts.append(f"gid {self.min_gid}-{self.max_gid}")
        if self.min_group_gid is not None:
            parts.append(f"group gid {self.min_group_gid}-{self.max_group_gid}")
        return f"POSIX ID pool ({', '.join(parts)}) for {scope}"

    @classmethod
    def get_url_name(cls):
        return "marketplace-posix-id-pool"

    def manages(self, namespace: str) -> bool:
        """Whether this pool has the given range ('uid', 'gid' or 'group_gid')."""
        return getattr(self, f"min_{namespace}") is not None

    @property
    def customer(self) -> structure_models.Customer:
        if self.service_provider_id:
            return self.service_provider.customer
        return self.offering.customer

    @property
    def scope(self) -> str:
        return "service_provider" if self.service_provider_id else "offering"

    @classmethod
    def resolve(cls, offering) -> "PosixIdPool | None":
        """Most-specific pool for an offering: its own pool, else the provider's."""
        pool = cls.objects.filter(offering=offering).first()
        if pool is not None:
            return pool
        return cls.objects.filter(
            service_provider__customer_id=offering.customer_id
        ).first()

    def clean(self):
        from . import posix_ids

        posix_ids.validate_pool(self)


class PosixIdentity(
    core_models.UuidMixin,
    TimeStampedModel,
):
    """
    Allocated POSIX identity for one principal, drawn from a :class:`PosixIdPool`.

    A principal is either a Waldur user (``user``) or a single non-user consumer
    row (``consumer``: RobotAccount, OfferingUserGroup or OfferingRoleGroup).
    Exactly one of the two is set. User and robot rows carry both a ``uid`` and a
    primary ``gid``; group rows carry only a ``gid``. This table is the source of
    truth; the values are mirrored into the consumer's ``backend_metadata`` for
    GLAuth and the site agent.

    A user identity is shared by every offering account of that user that
    resolves to the same pool, so one user has one UID and one primary GID per
    pool — the provider's LDAP tree sees a single consistent entry even when the
    user has accounts on several of the provider's offerings. An offering with
    its own pool resolves elsewhere and therefore gets its own identity.

    Deleting a consumer marks the row released (``released_at``) once no other
    consumer still uses it. Released values are recycled automatically: a
    released row leaves the partial-unique active set, so its value is offered
    again on the next allocation from the same pool and namespace. A released row
    with ``recyclable=False`` is withheld from that recycling — the retrofit and
    the re-point action set it, because the value is still present on the
    provider's filesystem until an operator has reconciled it. Released rows are
    retained as an audit trail.
    """

    pool = models.ForeignKey(
        PosixIdPool, on_delete=models.CASCADE, related_name="identities"
    )
    uid = models.BigIntegerField(null=True, blank=True)
    gid = models.BigIntegerField(null=True, blank=True)
    # Principal: exactly one of user / (content_type, object_id) is set.
    user = models.ForeignKey(
        core_models.User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="posix_identities",
    )
    content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, related_name="+", null=True, blank=True
    )
    object_id = models.PositiveIntegerField(null=True, blank=True)
    consumer = GenericForeignKey("content_type", "object_id")
    # The offering that first triggered the allocation. Audit only: a user
    # identity is shared by every offering that resolves to the same pool, so
    # this must not be read as "the offering this identity belongs to" — and
    # deleting it must not take the row (and the reservation the other
    # offerings' accounts depend on) with it.
    offering = models.ForeignKey(
        Offering,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="posix_identities",
    )
    released_at = models.DateTimeField(null=True, blank=True)
    recyclable = models.BooleanField(default=True)

    class Meta:
        verbose_name = _("POSIX identity")
        verbose_name_plural = _("POSIX identities")
        ordering = ["pool", "uid", "gid", "id"]
        constraints = [
            UniqueConstraint(
                fields=["pool", "uid"],
                condition=Q(released_at__isnull=True, uid__isnull=False),
                name="marketplace_posixidentity_active_uid",
            ),
            UniqueConstraint(
                fields=["pool", "gid"],
                condition=Q(released_at__isnull=True, gid__isnull=False),
                name="marketplace_posixidentity_active_gid",
            ),
            # Per pool, like the user constraint: an offering that gains its own
            # pool must still be able to allocate for a robot account or group
            # that already holds a value in the provider's pool.
            UniqueConstraint(
                fields=["pool", "content_type", "object_id"],
                condition=Q(released_at__isnull=True, content_type__isnull=False),
                name="marketplace_posixidentity_active_consumer",
            ),
            # One identity per user per pool: this is what makes the value shared
            # across the offerings of a provider that resolve to the same pool.
            UniqueConstraint(
                fields=["pool", "user"],
                condition=Q(released_at__isnull=True, user__isnull=False),
                name="marketplace_posixidentity_active_user",
            ),
            models.CheckConstraint(
                name="marketplace_posixidentity_exactly_one_principal",
                condition=(
                    Q(
                        user__isnull=False,
                        content_type__isnull=True,
                        object_id__isnull=True,
                    )
                    | Q(
                        user__isnull=True,
                        content_type__isnull=False,
                        object_id__isnull=False,
                    )
                ),
            ),
        ]
        indexes = [
            Index(
                fields=["content_type", "object_id"],
                name="mp_posixidentity_consumer_idx",
            ),
            Index(fields=["pool", "uid"], name="mp_posixidentity_pool_uid_idx"),
            Index(fields=["pool", "gid"], name="mp_posixidentity_pool_gid_idx"),
            Index(fields=["user"], name="mp_posixidentity_user_idx"),
        ]

    def __str__(self):
        principal = self.user if self.user_id else self.consumer
        return f"POSIX identity uid={self.uid} gid={self.gid} ({principal})"

    @classmethod
    def get_url_name(cls):
        return "marketplace-posix-identity"


class ServiceProviderProjectGroup(
    core_models.UuidMixin,
    TimeStampedModel,
):
    """
    One POSIX group per project that uses a service provider's services.

    The provider-level counterpart of :class:`OfferingUserGroup`, as
    :class:`ServiceProviderAccount` is of :class:`OfferingUser`: a project with
    resources on several offerings of the provider still gets one group and one
    GID, which is what a shared directory needs.

    ``name`` is fixed at creation (derived from the project slug by default),
    so a later slug change does not rename a group that the directory and file
    ownership depend on. ``gid`` is a projection of the group's
    :class:`PosixIdentity` in the provider's pool, ``None`` while no pool can
    supply one. A group whose project no longer has resources at the provider
    is kept, and so is its GID: files may still carry it. Even a hard-deleted
    project leaves its group behind, with ``project`` cleared.
    """

    NAME_PATTERN = r"[a-z_][a-z0-9_-]{0,31}"
    NAME_MAX_LENGTH = 32

    service_provider = models.ForeignKey(
        ServiceProvider, on_delete=models.CASCADE, related_name="project_groups"
    )
    project = models.ForeignKey(
        structure_models.Project,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="provider_project_groups",
    )
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    gid = models.BigIntegerField(null=True, blank=True)
    tracker = cast(FieldInstanceTracker, FieldTracker(fields=["name", "gid"]))

    class Meta:
        verbose_name = _("Service provider project group")
        ordering = ["name", "id"]
        unique_together = ("service_provider", "project")
        constraints = [
            # One name per directory; LDAP compares names case-insensitively.
            UniqueConstraint(
                "service_provider",
                Lower("name"),
                name="marketplace_spprojectgroup_unique_name",
            ),
        ]

    class Permissions:
        customer_path = "service_provider__customer"

    @classmethod
    def get_url_name(cls):
        return "marketplace-service-provider-project-group"

    def __str__(self):
        return f"{self.service_provider}: {self.name} ({self.gid})"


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
        verbose_name = _("Tag")
        ordering = ["name"]

    def __str__(self):
        return self.name

    @classmethod
    def get_url_name(cls):
        return "marketplace-tag"


class BaseServiceAccount(
    TimeStampedModel,
    core_models.UuidMixin,
    LoggableMixin,
    core_models.ErrorMessageMixin,
):
    """
    Abstract base class for service accounts.

    Provides common functionality for service accounts with username,
    description, and error handling. Used as base for different
    service account types.
    """

    username = models.CharField(max_length=32, blank=True)
    description = models.TextField(blank=True)
    state = FSMIntegerField(
        default=ServiceAccountState.OK,
        choices=ServiceAccountState.CHOICES,
    )
    get_state_display: Callable[[], Literal["OK", "Closed", "Erred"]]

    class Meta:
        abstract = True
        ordering = ["created", "id"]

    def get_log_fields(self):
        return ("username",)

    @transition(
        field=state, source=ServiceAccountState.ERRED, target=ServiceAccountState.OK
    )
    def set_state_ok(self):
        pass

    @transition(
        field=state,
        source=[ServiceAccountState.OK, ServiceAccountState.ERRED],
        target=ServiceAccountState.CLOSED,
    )
    def set_state_closed(self):
        pass

    @transition(field=state, source="*", target=ServiceAccountState.ERRED)
    def set_state_erred(self):
        pass


class ScopedServiceAccount(BaseServiceAccount):
    """
    Abstract scoped service account.

    Extends BaseServiceAccount with email and identifier fields.
    Provides scoped service account functionality with additional
    user details and scope-specific management.
    """

    class Meta(BaseServiceAccount.Meta):
        abstract = True

    email = models.EmailField(max_length=320, default="")
    preferred_identifier = models.CharField(max_length=32, blank=True)
    scope: Any

    def __str__(self):
        return f"Service account {self.username} for {self.scope}"


class ProjectServiceAccount(ScopedServiceAccount):
    """
    Service account scoped to projects.

    Provides service account functionality scoped to specific projects.
    Used for project-level resource access management and automation.
    """

    project = models.ForeignKey(
        on_delete=models.CASCADE,
        to=structure_models.Project,
        null=True,
        blank=True,
    )

    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(
            fields=["username", "email", "description", "preferred_identifier", "state"]
        ),
    )

    class Meta(ScopedServiceAccount.Meta):
        verbose_name = _("Project service account")

    def __str__(self):
        return f"Project service account {self.username} for {self.project}"


class CustomerServiceAccount(ScopedServiceAccount):
    """
    Service account scoped to customers.

    Provides service account functionality scoped to specific customers.
    Used for organization-level access management and automation.
    """

    customer = models.ForeignKey(
        on_delete=models.CASCADE,
        to=structure_models.Customer,
        null=True,
        blank=True,
    )

    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(
            fields=["username", "email", "description", "preferred_identifier", "state"]
        ),
    )

    class Meta(ScopedServiceAccount.Meta):
        verbose_name = _("Customer service account")

    def __str__(self):
        return f"Customer service account {self.username} for {self.customer}"


class RobotAccount(
    BaseServiceAccount, common_mixins.BackendMetadataMixin, core_models.BackendMixin
):
    """
    Automated service account for resources.

    Provides automated service account functionality with state management,
    key storage, and user access control. Used for automated resource
    access and API integration.
    """

    resource = models.ForeignKey(Resource, on_delete=models.CASCADE)
    keys = models.JSONField(blank=True, default=list)
    get_state_display: Callable[[], str]
    responsible_user = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=User,
        null=True,
        blank=True,
        related_name="+",
    )

    # Get base fields from BaseServiceAccount's tracker and add new ones
    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(fields=["username", "state", "resource", "type", "keys"]),
    )

    users = models.ManyToManyField(
        User, blank=True, help_text=_("Users who have access to this robot account.")
    )

    type = models.CharField(max_length=5, help_text=_("Type of the robot account."))

    state = FSMIntegerField(
        default=RobotAccountStates.REQUESTED, choices=RobotAccountStates.CHOICES
    )

    @transition(
        field=state,
        source=RobotAccountStates.REQUESTED,
        target=RobotAccountStates.CREATING,
    )
    def begin_creating(self):
        pass

    @transition(
        field=state,
        source=[RobotAccountStates.CREATING, RobotAccountStates.ERROR],
        target=RobotAccountStates.OK,
    )
    def set_ok(self):
        pass

    @transition(
        field=state,
        source=RobotAccountStates.OK,
        target=RobotAccountStates.REQUESTED_DELETION,
    )
    def request_deletion(self):
        pass

    @transition(
        field=state,
        source=RobotAccountStates.REQUESTED_DELETION,
        target=RobotAccountStates.DELETED,
    )
    def set_deleted(self):
        pass

    @transition(field=state, source="*", target=RobotAccountStates.ERROR)
    def set_error(self):
        pass

    class Meta:
        unique_together = ("resource", "type")
        ordering = ["created", "id"]

    def get_log_fields(self):
        return super().get_log_fields() + ("type",)

    def __str__(self):
        return f"Robot account {self.username} for {self.resource}"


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


class ResourceAccessEndpoint(core_models.UuidMixin, core_models.NameMixin):
    """
    Access endpoints for resources.

    Provides access endpoint functionality for resources with URL management.
    Used for defining access points and integration endpoints for resources.
    """

    url = core_fields.BackendURLField()
    resource = models.ForeignKey(
        on_delete=models.CASCADE, to=Resource, related_name="endpoints"
    )


class SoftwareCatalog(core_models.UuidMixin, TimeStampedModel):
    """
    Generic software catalog supporting multiple package management systems.

    Supports various catalog types:
    - binary_runtime: Pre-compiled software (EESSI)
    - source_package: Build recipes (Spack)
    - package_manager: Package manager repos (conda-forge, PyPI)
    """

    CATALOG_TYPE_CHOICES = [
        ("binary_runtime", _("Binary Runtime (EESSI)")),
        ("source_package", _("Source Package (Spack)")),
        ("package_manager", _("Package Manager (conda, pip)")),
    ]

    name = models.CharField(
        max_length=100, help_text=_("Catalog name (e.g., EESSI, Spack)")
    )
    version = models.CharField(
        max_length=50, help_text=_("Catalog version (e.g., 2023.06, 0.21.0)")
    )
    catalog_type = models.CharField(
        max_length=50,
        choices=CATALOG_TYPE_CHOICES,
        default="binary_runtime",  # Default to EESSI-like for existing catalogs
        help_text=_("Type of software catalog"),
    )
    source_url = models.URLField(blank=True, help_text=_("Catalog source URL"))
    description = models.TextField(blank=True)

    # Flexible storage for catalog-specific metadata
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Catalog-specific metadata (architecture maps, API endpoints, etc.)"
        ),
    )

    # Auto-update configuration
    auto_update_enabled = models.BooleanField(
        default=True,
        help_text=_("Whether to automatically update this catalog via scheduled tasks"),
    )
    last_update_attempt = models.DateTimeField(null=True, blank=True)
    last_successful_update = models.DateTimeField(null=True, blank=True)
    update_errors = models.TextField(blank=True)

    class Meta:
        unique_together = ("name", "version", "catalog_type")
        ordering = ["name", "catalog_type", "version", "id"]

    def __str__(self):
        return f"{self.name} {self.version} ({self.get_catalog_type_display()})"

    @property
    def supports_cpu_target_restrictions(self) -> bool:
        """Whether an offering link may restrict this catalog by CPU target.

        Binary runtimes (EESSI) publish CPU builds. Source catalogs such as
        Spack store other target types and do not use these restrictions.
        """
        return self.catalog_type == "binary_runtime"


class SoftwarePackage(core_models.UuidMixin, TimeStampedModel):
    """
    Generic software package supporting multiple catalog types.

    Includes common fields across EESSI, Spack, and other package systems.
    """

    catalog = models.ForeignKey(
        SoftwareCatalog, on_delete=models.CASCADE, related_name="packages"
    )
    name = models.CharField(max_length=200, db_index=True)
    description = models.TextField(blank=True)
    homepage = models.URLField(blank=True, null=True)

    # Generic classification fields (common across catalogs)
    categories = models.JSONField(
        default=list,
        blank=True,
        help_text=_("Package categories (e.g., ['bio', 'hpc', 'build-tools'])"),
    )
    licenses = models.JSONField(
        default=list,
        blank=True,
        help_text=_("Software licenses (e.g., ['GPL-3.0', 'MIT'])"),
    )
    maintainers = models.JSONField(
        default=list, blank=True, help_text=_("Package maintainers")
    )

    # Extension/hierarchy support (for Python packages, R packages, etc.)
    is_extension = models.BooleanField(
        default=False,
        help_text=_("Whether this package is an extension of another package"),
    )
    parent_softwares = models.ManyToManyField(
        "self",
        symmetrical=False,
        blank=True,
        related_name="extensions",
        help_text=_(
            "Parent packages for extensions (e.g., Python package within Python)"
        ),
    )

    class Meta:
        unique_together = ("catalog", "name")
        ordering = ["name", "id"]
        indexes = [
            models.Index(fields=["catalog", "name"]),
            models.Index(fields=["name"]),
            models.Index(fields=["is_extension"]),
        ]

    def __str__(self):
        return f"{self.name} ({self.catalog})"

    @property
    def extension_count(self):
        """Count of extension packages."""
        return self.extensions.count()


class SoftwareVersion(core_models.UuidMixin, TimeStampedModel):
    """
    Generic software version supporting multiple catalog types.

    Stores common version metadata and catalog-specific data in flexible fields.
    """

    package = models.ForeignKey(
        SoftwarePackage, on_delete=models.CASCADE, related_name="versions"
    )
    version = models.CharField(max_length=100)
    module_version = models.CharField(
        max_length=150,
        blank=True,
        default="",
        help_text=_("EESSI EasyBuild module version"),
    )
    release_date = models.DateField(null=True, blank=True)

    # Generic dependency tracking (catalog-agnostic)
    dependencies = models.JSONField(
        default=list,
        blank=True,
        help_text=_("Package dependencies (format varies by catalog type)"),
    )

    # Flexible metadata storage for all catalog-specific data
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Version-specific metadata (toolchains, build info, modules, etc.)"
        ),
    )

    class Meta:
        unique_together = ("package", "version", "module_version")
        ordering = ["package", "version", "module_version", "id"]
        indexes = [
            models.Index(fields=["package", "version"]),
            models.Index(fields=["package", "module_version"]),
            models.Index(fields=["version"]),
        ]

    def __str__(self):
        if self.module_version:
            return f"{self.package.name} {self.version} ({self.module_version})"
        return f"{self.package.name} {self.version}"

    @property
    def catalog_type(self):
        """Return the catalog type for this version."""
        return self.package.catalog.catalog_type

    def get_metadata_field(self, field_name, default=None):
        """Helper to get version metadata fields."""
        return self.metadata.get(field_name, default)


class SoftwareTarget(core_models.UuidMixin, TimeStampedModel):
    """
    Generic deployment target for software versions.

    Represents where/how software can be deployed - architecture for binary catalogs,
    build variants for source catalogs, etc.
    """

    version = models.ForeignKey(
        SoftwareVersion, on_delete=models.CASCADE, related_name="targets"
    )

    # Generic target identification
    target_type = models.CharField(
        max_length=50,
        db_index=True,
        default="architecture",
        help_text=_("Type of target (architecture, platform, variant, etc.)"),
    )
    target_name = models.CharField(
        max_length=100,
        db_index=True,
        default="generic",
        help_text=_("Target identifier (x86_64/generic, linux, variant_name, etc.)"),
    )

    # Optional secondary classification (for hierarchical targets)
    target_subtype = models.CharField(
        max_length=50,
        blank=True,
        db_index=True,
        help_text=_("Target subtype (microarchitecture, distribution, etc.)"),
    )

    # Generic path/location (filesystem path, URL, etc.)
    location = models.CharField(
        max_length=500,
        blank=True,
        help_text=_("Target location (CVMFS path, download URL, etc.)"),
    )

    # Flexible metadata for target-specific data
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Target-specific metadata (build options, system requirements, etc.)"
        ),
    )

    gpu_architectures = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            "List of GPU architectures this target supports (e.g., ['nvidia/cc70', 'nvidia/cc90'])"
        ),
    )

    class Meta:
        ordering = ["-created", "id"]
        unique_together = ("version", "target_type", "target_name", "target_subtype")
        indexes = [
            models.Index(fields=["target_type", "target_name"]),
            models.Index(fields=["version", "target_type"]),
            models.Index(fields=["target_type", "target_subtype"]),
        ]

    def __str__(self):
        if self.target_subtype:
            return f"{self.version} - {self.target_type}:{self.target_name}/{self.target_subtype}"
        return f"{self.version} - {self.target_type}:{self.target_name}"


class OfferingSoftwareCatalog(core_models.UuidMixin, TimeStampedModel):
    """
    Link between offerings and software catalogs with enabled targets.
    """

    offering = models.ForeignKey(
        "Offering", on_delete=models.CASCADE, related_name="software_catalogs"
    )
    catalog = models.ForeignKey(
        SoftwareCatalog, on_delete=models.CASCADE, related_name="offerings"
    )
    enabled_cpu_family = models.JSONField(
        default=list,
        help_text=_("List of enabled CPU families: ['x86_64', 'aarch64']"),
    )
    enabled_cpu_microarchitectures = models.JSONField(
        default=list,
        help_text=_("List of enabled CPU microarchitectures: ['generic', 'zen3']"),
    )
    partition = models.ForeignKey(
        "OfferingPartition",
        on_delete=models.CASCADE,
        related_name="software_catalogs",
        null=True,
        blank=True,
        help_text=_(
            "Optional SLURM partition this software catalog is associated with"
        ),
    )

    class Meta:
        unique_together = ("offering", "catalog")

    def __str__(self):
        return f"{self.offering.name} - {self.catalog}"


class OfferingPartition(core_models.UuidMixin, TimeStampedModel):
    """
    SLURM partition configuration for offerings.

    Stores SLURM partition information when an offering represents a SLURM cluster.
    Maps to SLURM partition_info_t struct fields.
    """

    offering = models.ForeignKey(
        Offering, on_delete=models.CASCADE, related_name="partitions"
    )

    # Basic partition info
    partition_name = models.CharField(
        max_length=255, help_text=_("Name of the SLURM partition")
    )

    # CPU configuration
    cpu_bind = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_("Default task binding policy (SLURM cpu_bind)"),
    )
    def_cpu_per_gpu = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Default CPUs allocated per GPU")
    )
    max_cpus_per_node = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Maximum allocated CPUs per node")
    )
    max_cpus_per_socket = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Maximum allocated CPUs per socket")
    )

    # Memory configuration (in MB)
    def_mem_per_cpu = models.PositiveBigIntegerField(
        null=True, blank=True, help_text=_("Default memory per CPU in MB")
    )
    def_mem_per_gpu = models.PositiveBigIntegerField(
        null=True, blank=True, help_text=_("Default memory per GPU in MB")
    )
    def_mem_per_node = models.PositiveBigIntegerField(
        null=True, blank=True, help_text=_("Default memory per node in MB")
    )
    max_mem_per_cpu = models.PositiveBigIntegerField(
        null=True, blank=True, help_text=_("Maximum memory per CPU in MB")
    )
    max_mem_per_node = models.PositiveBigIntegerField(
        null=True, blank=True, help_text=_("Maximum memory per node in MB")
    )

    # Time limits (in minutes)
    default_time = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Default time limit in minutes")
    )
    max_time = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Maximum time limit in minutes")
    )
    grace_time = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Preemption grace time in seconds")
    )

    # Node configuration
    max_nodes = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Maximum nodes per job")
    )
    min_nodes = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Minimum nodes per job")
    )

    # Resource exclusivity
    exclusive_topo = models.BooleanField(
        default=False, help_text=_("Exclusive topology access required")
    )
    exclusive_user = models.BooleanField(
        default=False, help_text=_("Exclusive user access required")
    )

    # Architecture
    cpu_arch = models.CharField(
        max_length=100,
        blank=True,
        help_text=_("CPU architecture of the partition (e.g., x86_64/amd/zen3)"),
    )
    gpu_arch = models.CharField(
        max_length=100,
        blank=True,
        help_text=_(
            "GPU architecture of the partition (e.g., nvidia/cc90, amd/gfx90a)"
        ),
    )

    # Scheduling configuration
    priority_tier = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text=_("Priority tier for scheduling and preemption"),
    )
    qos = models.CharField(
        max_length=255, blank=True, help_text=_("Quality of Service (QOS) name")
    )
    req_resv = models.BooleanField(
        default=False, help_text=_("Require reservation for job allocation")
    )

    class Meta:
        unique_together = ("offering", "partition_name")
        indexes = [
            models.Index(fields=["offering", "partition_name"]),
            models.Index(fields=["priority_tier"]),
        ]

    def __str__(self):
        return f"{self.offering.name} - {self.partition_name}"


# QoS names that are all digits collide with SLURM's numeric QoS id namespace
# and can be mis-resolved by name-or-id lookups; reject them.
NonNumericQoSNameValidator = RegexValidator(
    regex=r"^\d+$",
    inverse_match=True,
    message=_("QoS name cannot consist only of digits."),
)

# SLURM TRES strings: comma-separated <tres>=<count> pairs, where <tres> is a
# type[/name] or a numeric TRES id, e.g. "cpu=512,mem=64G,gres/gpu:a100=8" or
# "4=4320". Mirrors what sacctmgr's slurmdb_format_tres_str accepts, minus its
# silent coercions (a missing or non-numeric count becomes 0 there). Blank
# means unset.
_TRES_PAIR = r"([A-Za-z][\w/:.@-]*|[1-9]\d*)=\d+[KMGTPkmgtp]?"
TRESStringValidator = RegexValidator(
    regex=rf"^{_TRES_PAIR}(,{_TRES_PAIR})*$",
    message=_(
        "Enter comma-separated TRES limits such as 'cpu=512,mem=64G,gres/gpu=8'."
    ),
)


class SlurmOfferingQoS(core_models.UuidMixin, TimeStampedModel):
    """
    Quality of Service profile for a SLURM offering.

    Cluster-scoped named entity carrying QoS-level limits, mirroring SLURM's
    slurmdb_qos_rec_t. Not owned by a partition; partitions reference it via
    the ``SlurmPartitionQoS`` allow-list gate (SLURM AllowQos).
    """

    offering = models.ForeignKey(
        Offering, on_delete=models.CASCADE, related_name="qos_profiles"
    )
    name = models.CharField(
        max_length=255,
        validators=[NonNumericQoSNameValidator],
        help_text=_("Name of the SLURM QOS."),
    )
    description = models.CharField(max_length=255, blank=True)

    # Limit fields (mirror slurmdb_qos_rec_t; nullable = unset).
    max_nodes = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Maximum nodes per job")
    )
    min_nodes = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Minimum nodes per job")
    )
    default_time = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Default time limit in minutes")
    )
    max_time = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Maximum wall time in minutes")
    )
    grace_time = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Preemption grace time in seconds")
    )
    priority = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Scheduling priority")
    )
    grp_tres = models.CharField(
        max_length=255,
        blank=True,
        validators=[TRESStringValidator],
        help_text=_("Aggregate TRES the QOS may allocate at once (GrpTRES)"),
    )
    max_tres_per_job = models.CharField(
        max_length=255,
        blank=True,
        validators=[TRESStringValidator],
        help_text=_("Max TRES per job (MaxTRESPerJob)"),
    )
    max_tres_per_node = models.CharField(
        max_length=255,
        blank=True,
        validators=[TRESStringValidator],
        help_text=_("Max TRES per node (MaxTRESPerNode)"),
    )
    max_tres_per_user = models.CharField(
        max_length=255,
        blank=True,
        validators=[TRESStringValidator],
        help_text=_("Max TRES per user (MaxTRESPerUser)"),
    )
    min_tres_per_job = models.CharField(
        max_length=255,
        blank=True,
        validators=[TRESStringValidator],
        help_text=_("Min TRES per job (MinTRESPerJob)"),
    )
    max_tres_mins_per_job = models.CharField(
        max_length=255,
        blank=True,
        validators=[TRESStringValidator],
        help_text=_("Max TRES-minutes per job (MaxTRESMinsPerJob)"),
    )
    flags = models.CharField(
        max_length=255,
        blank=True,
        help_text=_("Comma-separated QOS flags (e.g. DenyOnLimit, OverPartQOS)"),
    )

    class Meta:
        unique_together = ("offering", "name")
        indexes = [models.Index(fields=["offering", "name"])]

    def __str__(self):
        return f"{self.offering.name} - {self.name}"


class SlurmPartitionQoS(core_models.UuidMixin, TimeStampedModel):
    """
    Allow-list link between a partition and a QoS (SLURM AllowQos gate).

    A partition with no ``SlurmPartitionQoS`` rows permits all of the
    offering's QoS (SLURM AllowQos=ALL). ``is_default`` seeds the association
    DefaultQOS; its absence models a mandatory ``--qos``.
    """

    partition = models.ForeignKey(
        OfferingPartition, on_delete=models.CASCADE, related_name="qos_options"
    )
    qos = models.ForeignKey(
        SlurmOfferingQoS, on_delete=models.CASCADE, related_name="partition_links"
    )
    is_default = models.BooleanField(
        default=False,
        help_text=_("Default QOS for this partition (seeds SLURM DefaultQOS)."),
    )

    def clean(self):
        super().clean()
        # The partition and the QoS must belong to the same offering. Enforced
        # at DB level by a trigger (see migration), mirrored here for a clean
        # ValidationError on the ORM/full_clean path.
        if (
            self.partition_id
            and self.qos_id
            and (self.partition.offering_id != self.qos.offering_id)
        ):
            raise ValidationError(
                _("Partition and QoS must belong to the same offering.")
            )

    class Meta:
        unique_together = ("partition", "qos")
        constraints = [
            models.UniqueConstraint(
                fields=["partition"],
                condition=Q(is_default=True),
                name="unique_default_qos_per_partition",
            )
        ]

    def __str__(self):
        return f"{self.partition.partition_name} - {self.qos.name}"


class ResourceProject(
    PermissionMixin,
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.ErrorMessageMixin,
    TimeStampedModel,
    SoftDeletableModel,
    structure_models.StructureLoggableMixin,
):
    """
    Sub-project within a resource.

    Represents a project-level entity within a resource (e.g., a Rancher project
    within a cluster resource). Enabled per-offering via the
    ``enable_resource_projects`` plugin option.
    """

    class States(ResourceStates):
        pass

    resource = models.ForeignKey(
        Resource,
        on_delete=models.CASCADE,
        related_name="projects",
    )
    description = models.TextField(blank=True, default="")
    backend_id = models.CharField(max_length=255, blank=True, default="")
    state = FSMIntegerField(
        default=States.CREATING,
        choices=States.CHOICES,
    )
    limits = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Dictionary mapping component types to quota values. "
            "Same format as Resource.limits."
        ),
    )
    current_usages = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Dictionary mapping component types to current usage amounts. "
            "Populated by backend synchronization."
        ),
    )
    # Creation audit: who created the sub-project via the API. NULL for
    # rows predating the field or created by system paths.
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_resource_projects",
    )
    removed_date = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="removed_resource_projects",
    )
    # Snapshot of the active UserRoles at soft-delete time. Used by the
    # recover action to optionally recreate roles or send invitations.
    # Mirrors structure.Project.termination_metadata.
    termination_metadata = models.JSONField(null=True, blank=True)

    # Mirrors classic Project (waldur_core/structure/models.py): objects returns
    # all rows (including soft-removed) so audit/admin code can resolve them;
    # available_objects is the active-only manager that viewsets use.
    objects = models.Manager()
    available_objects = SoftDeletableManager()

    def get_log_fields(self):
        return ("uuid", "name", "backend_id", "resource")

    class Meta:
        ordering = ["created", "id"]
        # Partial unique constraint: only enforce uniqueness for active rows so
        # a soft-deleted project can be recreated with the same name.
        constraints = [
            UniqueConstraint(
                fields=["resource", "name"],
                condition=Q(is_removed=False),
                name="uniq_active_resource_project_name_per_resource",
            ),
        ]
        # Default related-manager (e.g. resource.projects) returns all rows;
        # callers that want the active-only set should use
        # resource.projects(manager="available_objects").
        base_manager_name = "objects"

    class Permissions:
        customer_path = "resource__project__customer"
        project_path = "resource__project"

    @property
    def customer(self) -> structure_models.Customer:
        return self.resource.project.customer

    @property
    def project(self) -> structure_models.Project:
        return self.resource.project

    def __str__(self):
        return f"{self.name} ({self.resource})"

    @transition(
        field=state,
        source=[States.CREATING, States.UPDATING, States.ERRED],
        target=States.OK,
    )
    def set_state_ok(self):
        # ERRED is a valid source so a downstream operator (e.g.
        # waldur-site-agent's rancher-kc-crd plugin) can flip the RP
        # back to OK once a transient failure clears, without manual
        # intervention. Mirrors the Resource FSM (line ~1762) which
        # already allows the same recovery path.
        pass

    @transition(field=state, source="*", target=States.ERRED)
    def set_state_erred(self):
        pass

    @transition(
        field=state,
        source=States.OK,
        target=States.UPDATING,
    )
    def set_state_updating(self):
        pass

    @transition(
        field=state,
        source=States.OK,
        target=States.TERMINATING,
    )
    def set_state_terminating(self):
        pass

    @transition(
        field=state,
        source=States.TERMINATING,
        target=States.TERMINATED,
    )
    def set_state_terminated(self):
        pass

    def _soft_delete(self, using=None, terminated_by=None):
        """Soft-delete: capture+revoke roles, flag as removed, fire delete signals.

        Mirrors the classic Project soft-delete pattern (active roles snapshotted
        into termination_metadata then revoked, so the membership-changed signal
        fires and the helpdesk integration sees a clean turnover).
        """
        django_signals.pre_delete.send(
            sender=self.__class__, instance=self, using=using
        )

        active_roles = list(get_permissions(self))
        user_roles_data = [
            {
                "user_username": role.user.username,
                "user_first_name": role.user.first_name,
                "user_last_name": role.user.last_name,
                "user_email": role.user.email,
                "role_name": role.role.name,
                "created_by_username": role.created_by.username
                if role.created_by
                else None,
                "original_created": role.created.isoformat(),
                "original_expiration_time": role.expiration_time.isoformat()
                if role.expiration_time
                else None,
                "is_restored": False,
                "restored_at": None,
                "restored_by": None,
            }
            for role in active_roles
        ]
        if user_roles_data:
            self.termination_metadata = {
                "terminated_at": timezone.now().isoformat(),
                "terminated_by": terminated_by.username if terminated_by else None,
                "user_roles": user_roles_data,
            }
        for role in active_roles:
            role.revoke(
                current_user=terminated_by, reason="Resource project soft-delete"
            )

        self.is_removed = True
        self.removed_date = timezone.now()
        self.removed_by = terminated_by
        self.save(
            using=using,
            update_fields=[
                "is_removed",
                "removed_date",
                "removed_by",
                "termination_metadata",
            ],
        )
        django_signals.post_delete.send(
            sender=self.__class__, instance=self, using=using
        )

    def delete(self, using=None, soft=True, terminated_by=None, *args, **kwargs):
        """Soft delete by default; soft=False triggers a real DB delete."""
        if soft:
            self._soft_delete(using=using, terminated_by=terminated_by)
        else:
            return super(SoftDeletableModel, self).delete(using=using, *args, **kwargs)


class ResourceMemberSyncStatus(core_models.UuidMixin, TimeStampedModel):
    """Agent-reported propagation state of a single role grant.

    One row per (resource, user, scope, role name), written by the site
    agent via ``set_membership_sync_statuses``. The agent owns these rows
    and every report is complete: rows for grants it no longer lists are
    deleted, so a revoked grant's row cannot outlive the grant. Enabled per
    offering via the ``enable_membership_sync_status`` plugin option.

    A report writes only what changed, so an unchanged grant's row is left
    as it is: ``modified`` (TimeStampedModel) is when this grant's state
    last changed. When the agent last reported is
    ``ResourceMemberSyncReport.reported_at``.
    """

    class States:
        SYNCED = "synced"
        PENDING = "pending"
        MISSING_IN_IDP = "missing_in_idp"
        ERROR = "error"

        CHOICES = (
            (SYNCED, "Synced"),
            (PENDING, "Pending"),
            (MISSING_IN_IDP, "Missing in identity provider"),
            (ERROR, "Error"),
        )

    class ScopeTypes:
        RESOURCE = "resource"
        RESOURCE_PROJECT = "resource_project"

        CHOICES = (
            (RESOURCE, "Resource"),
            (RESOURCE_PROJECT, "Resource project"),
        )

    resource = models.ForeignKey(
        Resource,
        on_delete=models.CASCADE,
        related_name="member_sync_statuses",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="+",
    )
    scope_type = models.CharField(max_length=32, choices=ScopeTypes.CHOICES)
    resource_project = models.ForeignKey(
        ResourceProject,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="member_sync_statuses",
    )
    role_name = models.CharField(max_length=150)
    state = models.CharField(max_length=32, choices=States.CHOICES)
    message = models.TextField(blank=True, default="")

    class Meta:
        verbose_name = "Resource member sync status"
        verbose_name_plural = "Resource member sync statuses"
        indexes = [
            models.Index(fields=["resource", "user"]),
        ]

    def __str__(self):
        return f"{self.user.username} @ {self.resource.name} [{self.role_name}]: {self.state}"

    @property
    def report_key(self) -> tuple:
        """The grant this row reports on; a resource holds one row per key."""
        return (self.user_id, self.scope_type, self.resource_project_id, self.role_name)


class ResourceMemberSyncReport(models.Model):
    """When the site agent last reported a resource's member sync statuses.

    Kept apart from the status rows so that an unchanged report does not
    rewrite them, and apart from Resource so that a full ``Resource.save()``
    from a stale instance cannot roll it back.
    """

    resource = models.OneToOneField(
        Resource,
        on_delete=models.CASCADE,
        related_name="member_sync_report",
    )
    reported_at = models.DateTimeField()

    class Meta:
        verbose_name = "Resource member sync report"
        verbose_name_plural = "Resource member sync reports"

    def __str__(self):
        return f"{self.resource.name}: {self.reported_at}"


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
        Offering,
        on_delete=models.CASCADE,
    )
    status = FSMIntegerField(default=States.UNKNOWN, choices=States.CHOICES)
    last_request_timestamp = models.DateTimeField(
        _("time of latest backend request"), null=True, blank=True, editable=False
    )
    service_name = models.CharField(_("Service name"), max_length=150, default="")

    class Meta:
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

    offering = models.ForeignKey(to=Offering, on_delete=models.CASCADE)
    project = models.ForeignKey(to=structure_models.Project, on_delete=models.CASCADE)

    class Permissions:
        build_query = filter_by_backend_resource_permission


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
    offering = models.ForeignKey(to=Offering, on_delete=models.CASCADE)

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


class ResourceApiKey(
    core_models.UuidMixin,
    core_models.DescribableMixin,
    TimeStampedModel,
    core_models.ErrorMessageMixin,
):
    """One of a site-agent resource's API keys (e.g. an inference gateway key).

    A resource owns many keys. The site agent generates each key, applies it to
    the backend (e.g. a Kubernetes Secret entry keyed by client_id), and only
    then pushes the value here Fernet-encrypted — so a stored key is always one
    the backend already accepts. The state reuses the resource state vocabulary
    so the portal renders it with the standard StateIndicator.

    On an offering with ``enable_api_key_provisioning`` a key is also governed
    individually: it can be requested, assigned to a person, given per-component
    limits, restricted to some models, paused, resumed and deleted. Each of those
    is a command the agent carries out and acknowledges; ``pending_action`` names
    the one in flight.

    Its ``description`` is a note, such as which environment uses the key. It is
    not a setting of the key: no command carries it, and editing it issues none.
    """

    States = ResourceApiKeyStates
    Actions = ResourceApiKeyActions
    # Alone in allowed_models, it stands for every model, including ones the
    # offering adds later.
    ALL_MODELS = "*"

    resource = models.ForeignKey(
        to=Resource, on_delete=models.CASCADE, related_name="api_keys"
    )
    # The backend identity for this key (one gateway Secret entry). Assigned by
    # the agent, e.g. "<resource_backend_id>-1"; blank on a requested key until
    # the agent has created it.
    client_id = models.CharField(max_length=255, blank=True, db_index=True)
    key_ciphertext = core_fields.CiphertextField(blank=True)
    issued_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_(
            "When the agent last stored a value for this key: its creation or "
            "its latest rotation. Unlike modified, a pause or an edit leaves it "
            "alone."
        ),
    )
    state = FSMField(choices=States.CHOICES, default=States.CREATING)
    pending_action = models.CharField(
        max_length=16,
        choices=ResourceApiKeyActions.CHOICES,
        blank=True,
        default="",
        help_text=_(
            "The command the site agent is carrying out on this key. Kept when "
            "the key goes Erred, to show which command failed."
        ),
    )
    # SET_NULL rather than CASCADE: deleting the key row would take its usage
    # with it.
    user = models.ForeignKey(
        on_delete=models.SET_NULL,
        to=User,
        null=True,
        blank=True,
        related_name="resource_api_keys",
        help_text=_("Assignee. When set, only this user can reveal the key."),
    )
    spending_limits = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Limits per component type and period, as {component_type: {period: "
            "amount}}. Waldur pauses the key once its usage in a period reaches "
            "that period's limit."
        ),
    )
    allowed_models = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            'Models this key may call: ["*"] for every model, an empty list for none.'
        ),
    )
    current_usages = models.JSONField(
        null=True,
        blank=True,
        help_text=_(
            "Usage per component type in usage_period, as last reported by the "
            "site agent."
        ),
    )
    usage_period = models.DateField(
        null=True,
        blank=True,
        help_text=_(
            "The month current_usages covers (its first day). Earlier months are "
            "kept in usage_history."
        ),
    )
    usage_history = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Usage per component type of each month before usage_period: "
            '{"2026-09": {"token_cost": 12.5}}. Kept when the next month\'s usage '
            "comes in, and raised, never lowered, by usage reported late for the "
            "month. Never pruned: a total limit counts it."
        ),
    )
    estimated_cost = models.DecimalField(
        default=0,
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
        help_text=_(
            "What current_usages costs at the unit prices of the resource's plan, "
            "without discounts or credits. Recomputed on every usage report, so a "
            "plan price change shows at the key's next report."
        ),
    )
    paused_by_limit = models.BooleanField(
        default=False,
        help_text=_(
            "Waldur paused the key because its usage reached a limit. Such a key "
            "is resumed automatically once its usage is under its limits again: "
            "when the period of the limit resets, or when a limit is raised. A "
            "total limit never resets, so only raising or clearing it does."
        ),
    )
    limit_resumes_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=_(
            "When every limit that paused the key has reset, so that it resumes "
            "without a new usage report. Empty while a reached total limit holds "
            "the key: a total never resets, so the key resumes only when that "
            "limit is raised or cleared."
        ),
    )
    models_outdated = models.BooleanField(
        default=False,
        help_text=_(
            "The resource's model selection changed while the key could not take "
            "an update. Waldur sends one once the key settles."
        ),
    )
    rotation_due = models.BooleanField(
        default=False,
        help_text=_(
            "The key's assignee's account was deleted while the key could not be "
            "rotated: it was paused, its last command had failed, or one was in "
            "flight. Waldur rotates it once it settles, so the departed person's "
            "copy stops working. A rotation that settles clears it."
        ),
    )
    limit_pause_retries = models.PositiveSmallIntegerField(
        default=0,
        help_text=_(
            "How many times Waldur has issued again a limit pause the site agent "
            "failed to apply. Each retry waits twice as long as the one before, "
            "so a backend that stays down is not sent a pause every few minutes."
        ),
    )

    objects = managers.ResourceApiKeyQuerySet.as_manager()

    class Meta:
        verbose_name = _("Resource API key")
        constraints = [
            # A requested key has no client_id until the agent creates it, so
            # several can wait at once. A deleted key keeps its client_id, which
            # the agent must not hand out again: usage is attributed by it.
            UniqueConstraint(
                fields=["resource", "client_id"],
                condition=~Q(client_id=""),
                name="marketplace_resource_api_key_unique_client_id",
            ),
        ]

    @staticmethod
    def is_managed_for(resource: Resource) -> bool:
        """Whether the offering's backend supports per-key governance."""
        return bool(resource.offering.plugin_options.get("enable_api_key_provisioning"))

    @property
    def is_managed(self) -> bool:
        return self.is_managed_for(self.resource)

    @staticmethod
    def current_period() -> datetime.date:
        """The month current_usages is counted in: its first day."""
        return core_utils.month_start(timezone.now()).date()

    @property
    def monthly_limits(self) -> dict | None:
        """The month column of ``spending_limits``, for clients that know only monthly limits."""
        limits = {
            component_type: periods[SpendingLimitPeriods.MONTH]
            for component_type, periods in (self.spending_limits or {}).items()
            if periods.get(SpendingLimitPeriods.MONTH) is not None
        }
        return limits or None

    # Every acknowledgement clears pending_action: the command has settled.

    @transition(
        field=state,
        source=[States.CREATING, States.UPDATING, States.ERRED],
        target=States.OK,
    )
    def set_ok(self):
        self.pending_action = ""

    # Only a retry of a failed request: a new key is created, not transitioned.
    @transition(field=state, source=[States.ERRED], target=States.CREATING)
    def set_creating(self):
        self.pending_action = ResourceApiKeyActions.CREATE

    # Every command is also allowed from Erred so a failed one can be retried
    # from the portal instead of leaving the key stuck; issue_command decides
    # which of them an Erred key accepts.
    @transition(field=state, source=[States.OK, States.ERRED], target=States.UPDATING)
    def set_updating(self, action=ResourceApiKeyActions.ROTATE):
        self.pending_action = action

    @transition(field=state, source=[States.OK, States.ERRED], target=States.UPDATING)
    def set_pausing(self):
        self.pending_action = ResourceApiKeyActions.PAUSE

    # A resume, whoever issues it, ends a pause for the limit: if the key is still
    # over it, the next usage report pauses it again.
    @transition(
        field=state, source=[States.PAUSED, States.ERRED], target=States.UPDATING
    )
    def set_resuming(self):
        self.pending_action = ResourceApiKeyActions.RESUME
        self.paused_by_limit = False
        self.limit_resumes_at = None

    # From Updating only when a deletion takes the place of the command in
    # flight (issue_command's supersede); otherwise a busy key refuses it.
    @transition(
        field=state,
        source=[States.OK, States.PAUSED, States.ERRED, States.UPDATING],
        target=States.DELETING,
    )
    def set_deleting(self):
        self.pending_action = ResourceApiKeyActions.DELETE
        self.paused_by_limit = False
        self.limit_resumes_at = None

    # A requested key the agent has not created yet, or failed to create, has no
    # client_id: nothing at the backend to revoke, so it is dropped without a
    # command. A creation the agent reports later is refused, and the agent then
    # withdraws what it minted.
    @transition(
        field=state, source=[States.CREATING, States.ERRED], target=States.DELETED
    )
    def cancel_request(self):
        self.pending_action = ""
        self.key_ciphertext = ""

    @transition(
        field=state, source=[States.UPDATING, States.ERRED], target=States.PAUSED
    )
    def set_paused(self):
        self.pending_action = ""

    # The value is dropped: the backend has revoked it, so it can never be
    # revealed again. The row stays for the usage it carries.
    @transition(
        field=state, source=[States.DELETING, States.ERRED], target=States.DELETED
    )
    def set_deleted(self):
        self.pending_action = ""
        self.key_ciphertext = ""

    # Only from the transitional states (not OK, Paused or Deleted): a
    # late/duplicate erred report must not flip a key that has since settled.
    @transition(
        field=state,
        source=[States.CREATING, States.UPDATING, States.DELETING, States.ERRED],
        target=States.ERRED,
    )
    def set_erred(self):
        pass

    def __str__(self) -> str:
        return f"API key {self.client_id or self.uuid.hex} of {self.resource}"


class ResourceOptionSecret(TimeStampedModel):
    """The value of one of a resource's secret options, stored encrypted.

    An offering asks for a secret with an option of type ``secret``: a VPN
    pre-shared key, an API token, a kubeconfig. Its value is never part of the
    order's or the resource's attributes or options; it lives here alone,
    written with ``encryption.encrypt_value`` and read back only by the reveal
    actions.
    """

    class Sources:
        CUSTOMER = "customer"
        PROVIDER = "provider"

        CHOICES = (
            (CUSTOMER, "Customer"),
            (PROVIDER, "Provider"),
        )

    resource = models.ForeignKey(
        to=Resource, on_delete=models.CASCADE, related_name="option_secrets"
    )
    resource_id: int
    option_name = models.CharField(
        max_length=255,
        help_text=_("Name of the secret option, in the offering's options."),
    )
    value = core_fields.CiphertextField(
        help_text=_("The secret, encrypted with encryption.encrypt_value.")
    )
    source = models.CharField(
        max_length=16,
        choices=Sources.CHOICES,
        help_text=_("Who set the value: the customer or the provider."),
    )
    set_by = models.ForeignKey(
        to=User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=_("The user who last set the value."),
    )

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["resource", "option_name"],
                name="marketplace_resource_option_secret_unique",
            )
        ]

    def __str__(self) -> str:
        return f"Secret of option {self.option_name} of {self.resource}"


class ResourceApiKeyDailyUsage(TimeStampedModel):
    """A resource API key's usage of one component on one UTC date.

    Written when the site agent reports a key's usage per day. Day, week,
    quarter and year limits of the key are measured here, and the key's
    ``current_usages`` for a month that has daily amounts is their sum (see
    ``marketplace/api_key_spending_limits.py``). Keyed by component type, like
    the key's own limits and usages.
    """

    api_key = models.ForeignKey(
        on_delete=models.CASCADE, to=ResourceApiKey, related_name="daily_usages"
    )
    component_type = models.CharField(max_length=50)
    date = models.DateField()
    usage = models.DecimalField(default=0, decimal_places=2, max_digits=20)

    class Meta:
        ordering = ["date", "id"]
        constraints = [
            UniqueConstraint(
                fields=["api_key", "component_type", "date"],
                name="mp_resource_api_key_daily_usage_unique",
            ),
        ]
        indexes = [
            models.Index(
                fields=["api_key", "date"],
                name="mp_apikey_daily_key_date_idx",
            ),
        ]

    def __str__(self):
        return f"{self.api_key}, {self.component_type}, {self.date}"


reversion.register(Screenshot)
reversion.register(OfferingComponent)
reversion.register(PlanComponent)
reversion.register(Plan, follow=("components",))
# secret_options is excluded: it holds credentials that are encrypted at rest, and
# reversion would otherwise serialize the decrypted plaintext into version history.
# Reverting secrets is not a use case anyway. Existing history is scrubbed in a
# data migration (see 0270_scrub_secret_options_from_reversion).
reversion.register(
    Offering, follow=("components", "plans", "screenshots"), exclude=["secret_options"]
)
reversion.register(
    Resource,
    fields=[
        # Business-relevant fields to track:
        "name",
        "description",
        "slug",
        "state",
        "limits",
        "attributes",
        "options",
        "cost",
        "end_date",
        "downscaled",
        "restrict_member_access",
        "paused",
        # Note: plan_id is tracked to capture plan switches
        "plan",
    ],
)


class MaintenanceAnnouncement(
    core_models.UuidMixin,
    core_models.NameMixin,
    TimeStampedModel,
    LoggableMixin,
    core_models.BackendMixin,
):
    message = models.CharField(_("message"), max_length=2000, blank=True)
    internal_notes = models.CharField(_("internal notes"), max_length=2000, blank=True)
    maintenance_type = models.PositiveSmallIntegerField(
        choices=MaintenanceType.CHOICES,
        default=MaintenanceType.SCHEDULED,
        help_text=_("Type of maintenance being performed"),
    )

    state = FSMIntegerField(
        default=MaintenanceState.DRAFT, choices=MaintenanceState.CHOICES
    )

    scheduled_start = models.DateTimeField(
        help_text=_("When the maintenance is scheduled to begin")
    )
    scheduled_end = models.DateTimeField(
        help_text=_("When the maintenance is scheduled to complete")
    )
    actual_start = models.DateTimeField(
        null=True, blank=True, help_text=_("When the maintenance actually began")
    )
    actual_end = models.DateTimeField(
        null=True, blank=True, help_text=_("When the maintenance actually completed")
    )

    service_provider = models.ForeignKey(
        ServiceProvider,
        on_delete=models.CASCADE,
        related_name="maintenance_announcements",
        help_text=_("Service provider announcing the maintenance"),
    )

    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_maintenance_announcements",
    )

    external_reference_url = models.URLField(
        blank=True, help_text="Optional reference to an external maintenance tracker"
    )
    admin_announcement = models.OneToOneField(
        "notifications.AdminAnnouncement",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="maintenance_announcement",
        help_text="Associated admin announcement for this maintenance",
    )
    tracker = FieldTracker()

    class Meta:
        verbose_name = _("Maintenance announcement")
        verbose_name_plural = _("Maintenance announcements")
        ordering = ["-scheduled_start", "id"]

    class Permissions:
        customer_path = "service_provider__customer"

    @property
    def affected_offerings_count(self):
        """Count of affected offerings"""
        return self.affected_offerings.count()

    # Start/end deviations within this window count as on-time (see timing_bucket).
    TIMING_TOLERANCE = timedelta(minutes=15)

    @property
    def overrun_minutes(self):
        """Minutes actual_end ran past scheduled_end (negative = finished early);
        None until the maintenance has completed."""
        if not self.actual_end:
            return None
        return round((self.actual_end - self.scheduled_end).total_seconds() / 60)

    @property
    def start_delta_minutes(self):
        """Minutes actual_start deviated from scheduled_start (negative = started
        early); None until the maintenance has started."""
        if not self.actual_start:
            return None
        return round((self.actual_start - self.scheduled_start).total_seconds() / 60)

    @property
    def timing_bucket(self):
        """Classify timing against TIMING_TOLERANCE.

        One of: pending / overrun / late_start / early / on_time.
        Precedence: pending > overrun > late_start > early > on_time.
        Uses raw timedelta comparison so it stays in sync with the DB-level
        timing_bucket filter.
        """
        if not self.actual_start:
            return MaintenanceTimingBucket.PENDING
        tol = self.TIMING_TOLERANCE
        if self.actual_end and (self.actual_end - self.scheduled_end) > tol:
            return MaintenanceTimingBucket.OVERRUN
        if (self.actual_start - self.scheduled_start) > tol:
            return MaintenanceTimingBucket.LATE_START
        if self.actual_end and (self.actual_end - self.scheduled_end) < -tol:
            return MaintenanceTimingBucket.EARLY
        return MaintenanceTimingBucket.ON_TIME

    @transition(
        field=state, source=MaintenanceState.DRAFT, target=MaintenanceState.SCHEDULED
    )
    def schedule(self):
        """Publish the maintenance announcement"""
        pass

    @transition(
        field=state, source=MaintenanceState.SCHEDULED, target=MaintenanceState.DRAFT
    )
    def unschedule(self):
        """Unpublish the maintenance announcement"""
        pass

    @transition(
        field=state,
        source=MaintenanceState.SCHEDULED,
        target=MaintenanceState.IN_PROGRESS,
    )
    def start_maintenance(self):
        """Mark maintenance as started"""
        if not self.actual_start:
            self.actual_start = timezone.now()

    @transition(
        field=state,
        source=MaintenanceState.IN_PROGRESS,
        target=MaintenanceState.COMPLETED,
    )
    def complete_maintenance(self):
        """Mark maintenance as completed"""
        if not self.actual_end:
            self.actual_end = timezone.now()

    @transition(
        field=state,
        source=[MaintenanceState.DRAFT, MaintenanceState.SCHEDULED],
        target=MaintenanceState.CANCELLED,
    )
    def cancel_maintenance(self):
        """Cancel the maintenance"""
        pass

    def get_log_fields(self):
        return (
            "uuid",
            "name",
            "maintenance_type",
            "state",
            "scheduled_start",
            "scheduled_end",
            "service_provider",
            "created_by",
        )

    def __str__(self):
        return f"{self.name} - {self.state}"


class MaintenanceAnnouncementOffering(core_models.UuidMixin, TimeStampedModel):
    maintenance = models.ForeignKey(
        MaintenanceAnnouncement,
        on_delete=models.CASCADE,
        related_name="affected_offerings",
    )
    offering = models.ForeignKey(
        Offering, on_delete=models.CASCADE, related_name="maintenance_announcements"
    )
    impact_level = models.PositiveSmallIntegerField(
        choices=ImpactLevel.CHOICES,
        default=ImpactLevel.DEGRADED_PERFORMANCE,
        help_text=_("Expected impact on this offering"),
    )
    impact_description = models.TextField(
        blank=True,
        help_text=_("Specific description of how this offering will be affected"),
    )
    affected_partitions = models.JSONField(
        default=list,
        blank=True,
        help_text=_(
            "Partitions of the offering's cluster the maintenance takes down; "
            "empty means all of them. A site agent reserves only these "
            "for a partial outage."
        ),
    )

    class Meta:
        unique_together = ("maintenance", "offering")
        verbose_name = _("Maintenance affected offering")
        verbose_name_plural = _("Maintenance affected offerings")

    class Permissions:
        customer_path = "maintenance__service_provider__customer"

    def __str__(self):
        return f"{self.maintenance.name} affects {self.offering.name}"


class MaintenanceAnnouncementTemplate(
    core_models.UuidMixin, core_models.NameMixin, TimeStampedModel
):
    message = models.CharField(_("message"), max_length=2000, blank=True)
    maintenance_type = models.PositiveSmallIntegerField(
        choices=MaintenanceType.CHOICES,
        default=MaintenanceType.SCHEDULED,
        help_text=_("Type of maintenance being performed"),
    )

    service_provider = models.ForeignKey(
        ServiceProvider,
        on_delete=models.CASCADE,
        related_name="+",
        help_text=_("Service provider announcing the maintenance"),
    )

    tracker = FieldTracker()

    class Meta:
        verbose_name = _("Maintenance announcement")
        verbose_name_plural = _("Maintenance announcements")
        ordering = ["-created", "id"]

    class Permissions:
        customer_path = "service_provider__customer"

    def __str__(self):
        return f"{self.name} - {self.get_maintenance_type_display()}"


class MaintenanceAnnouncementOfferingTemplate(core_models.UuidMixin, TimeStampedModel):
    maintenance_template = models.ForeignKey(
        MaintenanceAnnouncementTemplate,
        on_delete=models.CASCADE,
        related_name="affected_offerings",
    )
    offering = models.ForeignKey(Offering, on_delete=models.CASCADE, related_name="+")
    impact_level = models.PositiveSmallIntegerField(
        choices=ImpactLevel.CHOICES,
        default=ImpactLevel.DEGRADED_PERFORMANCE,
        help_text=_("Expected impact on this offering"),
    )
    impact_description = models.TextField(
        blank=True,
        help_text=_("Specific description of how this offering will be affected"),
    )

    class Meta:
        unique_together = ("maintenance_template", "offering")
        verbose_name = _("Maintenance affected offering")
        verbose_name_plural = _("Maintenance affected offerings")

    class Permissions:
        customer_path = "maintenance_template__service_provider__customer"

    def __str__(self):
        return f"{self.maintenance_template.name} affects {self.offering.name}"


class CourseAccount(
    core_models.UuidMixin,
    TimeStampedModel,
    LoggableMixin,
    core_models.ErrorMessageMixin,
    core_models.DescribableMixin,
):
    project = models.ForeignKey(
        to=structure_models.Project,
        on_delete=models.CASCADE,
    )
    user = models.ForeignKey(
        to=core_models.User,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
    )
    state = FSMIntegerField(
        default=CourseAccountState.OK,
        choices=CourseAccountState.choices,
    )
    email = models.EmailField(max_length=320, default="")
    tracker = cast(
        FieldInstanceTracker,
        FieldTracker(fields=["email", "description", "state", "user"]),
    )
    get_state_display: Callable[[], Literal["OK", "Closed", "Erred"]]

    class Meta:
        verbose_name = _("Course account")
        ordering = ["created", "id"]

    def __str__(self):
        user_name = self.user.username if self.user else "unknown"
        return f"Course account for {user_name} in {self.project}"

    @transition(
        field=state,
        source=[CourseAccountState.ERRED, CourseAccountState.PENDING],
        target=CourseAccountState.OK,
    )
    def set_state_ok(self):
        pass

    @transition(
        field=state,
        # PENDING is included because closing goes through it too: the
        # destroy action and the project pre_delete handler both move the
        # account to PENDING before the close task actually runs.
        source=[
            CourseAccountState.OK,
            CourseAccountState.ERRED,
            CourseAccountState.PENDING,
        ],
        target=CourseAccountState.CLOSED,
    )
    def set_state_closed(self):
        pass

    @transition(field=state, source="*", target=CourseAccountState.ERRED)
    def set_state_erred(self):
        pass

    @transition(field=state, source="*", target=CourseAccountState.PENDING)
    def set_state_pending(self):
        pass


class ResourceLimitChangeRequest(
    core_models.UuidMixin, core_mixins.ReviewMixin, LoggableMixin
):
    """
    Request from project member (without UPDATE_RESOURCE_LIMITS) to change resource limits.
    Organization owners can approve or reject.
    """

    class Meta:
        ordering = ["created", "id"]
        verbose_name = _("Resource limit change request")
        verbose_name_plural = _("Resource limit change requests")
        constraints = [
            models.UniqueConstraint(
                fields=["resource", "created_by"],
                condition=models.Q(state=ReviewStates.PENDING),
                name="unique_pending_limit_change_request_per_resource_and_user",
            )
        ]

    class Permissions:
        customer_path = "resource__project__customer"
        project_path = "resource__project"

    tracker = cast(FieldInstanceTracker, FieldTracker())
    resource = models.ForeignKey(
        Resource,
        on_delete=models.CASCADE,
        related_name="limit_change_requests",
    )
    requested_limits = models.JSONField()
    created_by = models.ForeignKey(
        "core.User",
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
    )

    def get_log_fields(self):
        return ("uuid", "state")

    def __str__(self):
        return f"Limit change request for {self.resource} ({self.get_state_display()})"


class ResourceEndDateChangeRequest(
    core_models.UuidMixin, core_mixins.ReviewMixin, LoggableMixin
):
    """
    Request from a project member who may not change the resource end date
    themselves. Users holding that permission approve or reject it, and approval
    writes the date onto the resource — no order is involved.

    The decision does not have to be taken inside Waldur: the request is
    published as an observable event and carries a ``backend_id``, so an
    external approval system can pick it up, record its own identifier, and call
    approve or reject when its verdict is known.
    """

    class Meta:
        ordering = ["created", "id"]
        verbose_name = _("Resource end date change request")
        verbose_name_plural = _("Resource end date change requests")
        constraints = [
            models.UniqueConstraint(
                fields=["resource", "created_by"],
                condition=models.Q(state=ReviewStates.PENDING),
                name="unique_pending_end_date_request_per_resource_and_user",
            )
        ]

    class Permissions:
        customer_path = "resource__project__customer"
        project_path = "resource__project"

    tracker = cast(FieldInstanceTracker, FieldTracker())
    resource = models.ForeignKey(
        Resource,
        on_delete=models.CASCADE,
        related_name="end_date_change_requests",
    )
    requested_end_date = models.DateField(
        help_text=_("The requested new end date for the resource"),
    )
    created_by = models.ForeignKey(
        "core.User",
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
    )
    comment = models.TextField(
        blank=True,
        null=True,
        help_text=_("Optional comment from the requester"),
    )
    backend_id = models.CharField(
        max_length=255,
        blank=True,
        help_text=_(
            "Identifier of this request in an external approval system. Empty "
            "means it has not been submitted there yet."
        ),
    )

    def get_log_fields(self):
        return ("uuid", "state")

    def __str__(self):
        return (
            f"End date change request for {self.resource} ({self.get_state_display()})"
        )


class OfferingMerge(core_models.UuidMixin, TimeStampedModel):
    """A staff request to move everything that belongs to ``sources`` onto ``target``.

    The merge engine in ``offering_merge.py`` drives it through its lifecycle:
    a preview is computed and stored, the executor re-computes it under lock and
    refuses if anything changed, then repoints every row the coverage registry
    lists and archives the sources. Each write is journalled as an
    :class:`OfferingMergeChange`, which is what undo replays.

    Offerings are never deleted by a merge: ``Resource.offering`` cascades.
    """

    class States:
        DRAFT = "draft"
        PREVIEWED = "previewed"
        QUEUED = "queued"
        RUNNING = "running"
        DONE = "done"
        FAILED = "failed"
        UNDOING = "undoing"
        UNDONE = "undone"

        CHOICES = (
            (DRAFT, "Draft"),
            (PREVIEWED, "Previewed"),
            (QUEUED, "Queued"),
            (RUNNING, "Running"),
            (DONE, "Done"),
            (FAILED, "Failed"),
            (UNDOING, "Undoing"),
            (UNDONE, "Undone"),
        )

        # The record, and its mappings, may still be edited or deleted.
        EDITABLE = (DRAFT, PREVIEWED)
        # A preview may be computed and stored.
        PREVIEWABLE = (DRAFT, PREVIEWED, FAILED)

    class InvoicePolicies:
        OPEN_MONTH = "open_month"
        ALL_MONTHS = "all_months"

        CHOICES = (
            (OPEN_MONTH, "Current open month only"),
            (ALL_MONTHS, "All months"),
        )

    sources = models.ManyToManyField(Offering, related_name="+")
    target = models.ForeignKey(Offering, on_delete=models.PROTECT, related_name="+")
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    plan_mapping = models.JSONField(
        default=dict,
        blank=True,
        help_text=_("Source plan UUID (hex) to target plan UUID (hex)."),
    )
    component_mapping = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Per source offering UUID (hex): source component type to target "
            "component type."
        ),
    )
    attribute_key_mapping = models.JSONField(
        default=dict,
        blank=True,
        help_text=_("Order and resource answer key renames: old key to new key."),
    )
    invoice_policy = models.CharField(
        max_length=20,
        choices=InvoicePolicies.CHOICES,
        default=InvoicePolicies.OPEN_MONTH,
    )
    state = FSMField(max_length=20, default=States.DRAFT, choices=States.CHOICES)
    preview = models.JSONField(default=dict, blank=True)
    verification = models.JSONField(default=dict, blank=True)
    progress = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Execution progress: the current step, steps and rows done and in "
            "total. Committed outside the merge's transaction while it runs."
        ),
    )
    error_message = models.TextField(blank=True)

    class Meta:
        ordering = ["-created", "id"]

    def __str__(self):
        return f"Offering merge {self.uuid.hex} into {self.target} ({self.state})"

    @classmethod
    def get_url_name(cls):
        return "marketplace-offering-merge"

    @transition(
        field=state,
        source=[States.DRAFT, States.PREVIEWED, States.FAILED],
        target=States.PREVIEWED,
    )
    def set_previewed(self):
        pass

    @transition(field=state, source=States.PREVIEWED, target=States.DRAFT)
    def set_draft(self):
        """An edit invalidates the stored preview."""

    @transition(field=state, source=States.PREVIEWED, target=States.QUEUED)
    def set_queued(self):
        """Execution was requested; a second request is refused from here on."""

    @transition(
        field=state, source=[States.PREVIEWED, States.QUEUED], target=States.RUNNING
    )
    def set_running(self):
        pass

    @transition(field=state, source=States.RUNNING, target=States.DONE)
    def set_done(self):
        pass

    @transition(
        field=state,
        source=[States.PREVIEWED, States.QUEUED, States.RUNNING],
        target=States.FAILED,
    )
    def set_failed(self):
        pass

    @transition(field=state, source=States.DONE, target=States.UNDOING)
    def set_undoing(self):
        """Undo was requested; a second request is refused from here on."""

    @transition(field=state, source=States.UNDOING, target=States.DONE)
    def set_undo_refused(self):
        """Undo was refused or failed; the merge is still in effect."""

    @transition(field=state, source=[States.DONE, States.UNDOING], target=States.UNDONE)
    def set_undone(self):
        pass


class OfferingMergeChange(models.Model):
    """One journalled write of an offering merge: which row, which field, before and after.

    ``field`` is the column's attname (``offering_id``, ``limits``, ``state``);
    values are JSON — ids for foreign keys, whole documents for JSON fields.
    Undo replays these in reverse order.
    """

    merge = models.ForeignKey(
        OfferingMerge, on_delete=models.CASCADE, related_name="changes"
    )
    model = models.CharField(
        max_length=150, help_text=_("Model label, e.g. marketplace.Resource.")
    )
    object_id = models.BigIntegerField()
    field = models.CharField(max_length=150)
    old_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]
        indexes = [
            models.Index(fields=["merge", "model", "field"]),
        ]

    def __str__(self):
        return f"{self.model}#{self.object_id}.{self.field}"


class DemoPresetLoad(TimeStampedModel, core_models.UuidMixin):
    """One load of a demo preset, run in the background.

    A load deletes every user, so this table has no foreign key to one: a
    cascade from ``core_user`` would empty it mid-load. ``requested_by`` keeps
    the caller's username instead.
    """

    class States:
        PENDING = "pending"
        RUNNING = "running"
        DONE = "done"
        ERRED = "erred"

        ACTIVE = (PENDING, RUNNING)
        CHOICES = (
            (PENDING, "Pending"),
            (RUNNING, "Running"),
            (DONE, "Done"),
            (ERRED, "Erred"),
        )

    preset = models.CharField(max_length=255)
    state = models.CharField(
        max_length=20, choices=States.CHOICES, default=States.PENDING
    )
    options = models.JSONField(
        default=dict,
        blank=True,
        help_text=_("Load options: cleanup_first, skip_users, skip_roles."),
    )
    requested_by = models.CharField(max_length=255, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True)
    output = models.TextField(blank=True)

    class Meta:
        ordering = ["-created", "-id"]

    def __str__(self):
        return f"{self.preset} ({self.state})"


def offering_template_document_hash(document) -> str:
    """A digest of a template document that ignores key order and formatting.

    The database stores documents as jsonb, which reorders keys, so the
    digest is taken over a canonical serialisation.
    """
    canonical = json.dumps(
        document, sort_keys=True, separators=(",", ":"), default=str
    ).encode()
    return hashlib.sha256(canonical).hexdigest()


class OfferingTemplate(TimeStampedModel, core_models.UuidMixin):
    """A complete offering setup that a new offering can start from.

    The document is in the format export_offering writes, extended with the
    agent configuration and the parameters a provider supplies. It never
    carries a customer, secrets, resources or people. Staff author templates,
    save one from an offering, or load one from a preset shipped with the
    marketplace -- a copy that keeps no link to the preset. Offering creators
    see the published ones.
    """

    name = models.CharField(max_length=150, unique=True)
    description = models.TextField(blank=True)
    offering_type = models.CharField(max_length=100)
    document = models.JSONField()
    schema_version = models.PositiveSmallIntegerField()
    is_published = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    version = models.PositiveIntegerField(
        default=1,
        editable=False,
        help_text=(
            "Incremented whenever the document changes; name, description and "
            "publication leave it as it is."
        ),
    )

    # Who is saving the template, for the version snapshot; set by the caller
    # before save, as a template's creator is not who edits it later.
    edited_by = None

    versions: models.Manager["OfferingTemplateVersion"]

    class Meta:
        ordering = ["name", "id"]

    def __str__(self):
        return self.name

    @classmethod
    def get_url_name(cls):
        return "marketplace-offering-template"

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        with transaction.atomic():
            created = self.pk is None
            changed = False
            if not created and (update_fields is None or "document" in update_fields):
                # Locked, so that two concurrent edits cannot take the same
                # version number.
                stored = (
                    OfferingTemplate.objects.select_for_update()
                    .filter(pk=self.pk)
                    .values_list("document", "version")
                    .first()
                )
                if stored is not None and offering_template_document_hash(
                    stored[0]
                ) != offering_template_document_hash(self.document):
                    self.version = stored[1] + 1
                    changed = True
                    if update_fields is not None:
                        kwargs["update_fields"] = [*update_fields, "version"]
            super().save(*args, **kwargs)
            if created or changed:
                OfferingTemplateVersion.objects.create(
                    template=self,
                    number=self.version,
                    document=self.document,
                    document_hash=offering_template_document_hash(self.document),
                    created_by=self.edited_by or (self.created_by if created else None),
                )


class OfferingTemplateVersion(TimeStampedModel):
    """A snapshot of an offering template's document, one per version."""

    template = models.ForeignKey(
        OfferingTemplate, on_delete=models.CASCADE, related_name="versions"
    )
    number = models.PositiveIntegerField()
    document = models.JSONField()
    document_hash = models.CharField(max_length=64)
    created_by = models.ForeignKey(
        core_models.User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        ordering = ["number", "id"]
        constraints = [
            UniqueConstraint(
                fields=["template", "number"],
                name="marketplace_offering_template_version_unique_number",
            )
        ]

    def __str__(self):
        return f"{self.template} v{self.number}"
