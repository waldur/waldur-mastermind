import datetime
import functools
import ipaddress
import json
import logging
import re
from decimal import Decimal, localcontext
from typing import Literal, cast

import jwt
import regex
from dateutil.parser import parse as parse_datetime
from django import forms
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import (
    MultipleObjectsReturned,
    ObjectDoesNotExist,
    ValidationError,
)
from django.core.validators import DomainNameValidator
from django.db import IntegrityError, transaction
from django.db.models import (
    Count,
    Prefetch,
    Q,
    QuerySet,
)
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from drf_spectacular.drainage import set_override
from drf_spectacular.utils import extend_schema_field
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.reverse import reverse
from rest_framework.utils import html

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist import utils as checklist_utils
from waldur_core.configuration import config
from waldur_core.core import access
from waldur_core.core import serializers as core_serializers
from waldur_core.core import signals as core_signals
from waldur_core.core import utils as core_utils
from waldur_core.core import validators as core_validators
from waldur_core.core.enums import CoreStates
from waldur_core.core.fields import NaturalChoiceField
from waldur_core.core.models import (
    DESCRIPTION_LENGTH,
    User,
)
from waldur_core.core.permissions import has_staff_access, has_support_access
from waldur_core.core.validators import BackendURLValidator
from waldur_core.media.validators import ImageValidator
from waldur_core.permissions import models as permission_models
from waldur_core.permissions import serializers as permission_serializers
from waldur_core.permissions.enums import TYPE_MAP, PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import (
    count_users,
    get_permissions,
    has_permission,
    has_permission_on_any_source,
)
from waldur_core.quotas.serializers import QuotaSerializer
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure import utils as structure_utils
from waldur_core.structure.executors import ServiceSettingsCreateExecutor
from waldur_core.structure.managers import (
    get_connected_customers,
)
from waldur_core.structure.serializers import get_options_serializer_class
from waldur_mastermind.common import formula as common_formula
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.common.serializers import (
    CIDR_FIELD_TYPE,
    CIDR_POLICY_KEYS,
    IPSEC_POLICY_KEYS,
    IPSEC_VPN_CONFIG_FIELD_TYPE,
    K8S_CLUSTER_CONFIG_FIELD_TYPE,
    K8S_EGRESS_RULES_FIELD_TYPE,
    K8S_INFRASTRUCTURE_MODES,
    K8S_TOPOLOGY_DATACENTER_COUNTS,
    K8S_TOPOLOGY_MODES,
    MAX_PATTERN_LENGTH,
    MAX_TRANSFORM_AFFIX_LENGTH,
    PATTERN_FIELD_TYPES,
    SECRET_FIELD_TYPE,
    SECRET_POLICY_KEYS,
    TRANSFORM_CASES,
    TRANSFORM_FIELD_TYPES,
    VISIBLE_IF_FIELD_TYPES,
    CidrOptionPolicySerializer,
    CidrPolicySerializer,
    IpsecPhase1PolicySerializer,
    IpsecPhase2PolicySerializer,
    K8sEgressRuleSerializer,
    SecretPolicySerializer,
    compile_option_pattern,
    get_hidden_options,
    get_submitted_secrets,
    option_pattern_matches,
    strip_option_affixes,
    validate_cidr_policy,
    validate_ipsec_policy,
    validate_options,
    validate_secret_policy,
)
from waldur_mastermind.common.utils import prices_are_equal
from waldur_mastermind.marketplace import (
    attribute_types,
    billing_mode,
    display_limits,
    hooks,
    k8s_egress,
    k8s_sites,
    model_lists,
    models,
    network_options,
    permissions,
    plugins,
    utils,
)
from waldur_mastermind.marketplace.accounts import utils as accounts_utils

# The smallest price step, used to render prices with a fixed number of places.
from waldur_mastermind.marketplace.accounts.serializers import (
    OfferingUserSerializer,
    UserProfileAttributeFieldsMixin,
)
from waldur_mastermind.marketplace.api_keys import (
    spending_limits,
)
from waldur_mastermind.marketplace.api_keys.serializers import (
    SpendingLimitBoundsSerializer,
    validate_api_key_options,
)
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.catalog.utils import (
    MAX_EXPIRATION_REMINDER_DAYS,
    MAX_EXPIRATION_REMINDERS,
    get_service_provider_resources,
    get_service_provider_user_ids,
    validate_attributes,
)
from waldur_mastermind.marketplace.enums import (
    DEPLOYMENT_MODE_MANAGED,
    DEPLOYMENT_MODE_SELF_MANAGED,
    INSTANCE_METRIC_KEYS,
    LEGACY_SITE_AGENT_OFFERING,
    MAX_LIMIT_DECIMAL_PLACES,
    OPENSTACK_TENANT_OFFERING,
    SWAPPABLE_OFFERING_TYPES,
    VOLUME_METRIC_KEYS,
    AccountScopes,
    AccountSettingSources,
    BillingModes,
    BillingTypes,
    DiscountAggregations,
    LimitDecreasePolicies,
    LimitPeriods,
    OfferingStates,
    OfferingUserStates,
    OfferingUserStatesType,
    RenewalLimitDecreasePolicies,
    RenewalTerms,
    ResourceAction,
    ResourceStates,
    S3BrowserFlavors,
    UsageLimitAction,
    normalize_offering_type,
)
from waldur_mastermind.marketplace.fields import PublicPlanField
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.plugins import manager
from waldur_mastermind.marketplace.posix.serializers import validate_posix_path
from waldur_mastermind.marketplace.shared.fields import (  # noqa: F401
    MAX_DAILY_USAGE_ITEMS,
    ComponentDailyUsageItemSerializer,
    LimitValueField,
)
from waldur_mastermind.marketplace.site_agent import (
    agent_configuration as site_agent_configuration,
)
from waldur_mastermind.marketplace.site_agent.serializers import (
    add_integration_status,
    refuse_agent_configuration_of_other_types,
    validate_agent_configuration_scope,
    validate_agent_configuration_trust,
)
from waldur_mastermind.marketplace.slurm_qos.serializers import (
    NestedPartitionSerializer,
    NestedQoSSerializer,
    PartitionSummarySerializer,
)
from waldur_mastermind.marketplace.software_catalog.serializers import (
    CatalogSummarySerializer,
)
from waldur_mastermind.marketplace.usage import derived_limits
from waldur_mastermind.marketplace.utils import UsernameGenerationPolicy

PRICE_QUANTUM = Decimal(1).scaleb(-common_mixins.PRICE_DECIMAL_PLACES)

logger = logging.getLogger(__name__)

# Maximum prepaid renewal duration in months (50 years).
MAX_RENEWAL_MONTHS = 600


MAX_ORDER_NOTIFICATION_EMAILS = 10


MAX_ORDER_NOTIFICATION_ROLES = 10


def validate_auto_approve_for_roles_is_staff_only(request, instance, plugin_options):
    """Reject a request not acting as staff setting or changing
    auto_approve_for_roles. The consumer-approval skip it grants is a
    staff-controlled policy, so it is locked at both creation and update,
    regardless of who edits the offering."""
    if has_staff_access(request) or "auto_approve_for_roles" not in plugin_options:
        return
    old_value = (
        instance.plugin_options.get("auto_approve_for_roles", []) if instance else []
    )
    if old_value != plugin_options["auto_approve_for_roles"]:
        raise rf_exceptions.ValidationError(
            {"plugin_options": _("Only staff can change the auto-approval roles.")}
        )


def validate_uses_robot_accounts(instance, plugin_options):
    """Robot-account mode and automatic offering users are alternative models.

    ``uses_robot_accounts`` tells an integrator to provision per-resource robot
    accounts instead of offering users. It does not gate ``RobotAccount``
    creation: an offering that uses offering users can still have robot accounts
    (for example a Lexis/HEAppE link) without this flag.
    """
    if not plugin_options:
        return
    merged = dict((instance.plugin_options or {}) if instance else {})
    merged.update(plugin_options)
    if merged.get("uses_robot_accounts") and merged.get(
        "service_provider_can_create_offering_user"
    ):
        raise rf_exceptions.ValidationError(
            {
                "plugin_options": _(
                    "uses_robot_accounts cannot be combined with "
                    "service_provider_can_create_offering_user."
                )
            }
        )


# Options that only mean something with enable_api_key_provisioning, with the
# value an offering that does not set them has.
def validate_disable_grace_period_is_staff_only(
    request, instance, plugin_options, replace=False
):
    """Reject a request not acting as staff setting or changing the grace period.

    ``grace_period_days`` and the legacy ``disable_grace_period`` override the
    organization and project grace period. That is a staff-controlled policy,
    locked at both creation and update, regardless of who edits the offering.

    The length the offering resolves is compared, not the raw keys: writing
    ``grace_period_days`` also removes the legacy flag, so a null that matches
    an absent key can still turn the setting off. ``replace`` is for an import,
    which stores the sent options as they are.
    """
    if has_staff_access(request):
        return
    if (
        "disable_grace_period" not in plugin_options
        and "grace_period_days" not in plugin_options
    ):
        return
    stored = (instance.plugin_options or {}) if instance else {}
    if replace:
        after = dict(plugin_options)
    else:
        after = {**stored, **plugin_options}
        if "grace_period_days" in plugin_options:
            after.pop("disable_grace_period", None)
    before_days = models.Offering.grace_period_days_from(stored)
    if models.Offering.grace_period_days_from(after) != before_days:
        raise rf_exceptions.ValidationError(
            {"plugin_options": _("Only staff can change the grace-period setting.")}
        )


def validate_include_purchase_orders_in_operator_report_is_staff_only(
    request, instance, plugin_options
):
    """The operator report mails purchase orders to the addresses staff set, so
    only staff decide which offerings' purchase orders go there."""
    key = "include_purchase_orders_in_operator_report"
    if has_staff_access(request) or key not in plugin_options:
        return
    old_value = instance.plugin_options.get(key, False) if instance else False
    if old_value != plugin_options[key]:
        raise rf_exceptions.ValidationError(
            {
                "plugin_options": _(
                    "Only staff can change whether purchase orders go to the "
                    "operator report."
                )
            }
        )


def validate_staff_only_plugin_options(
    request, instance, plugin_options, replace=False
):
    """Every plugin option only staff may set or change, checked together so
    that offering create, update_integration and import cannot drift apart.
    ``replace`` is for an import, whose plugin_options replace the stored ones."""
    validate_auto_approve_for_roles_is_staff_only(request, instance, plugin_options)
    validate_disable_grace_period_is_staff_only(
        request, instance, plugin_options, replace=replace
    )
    validate_expiration_reminders_is_staff_only(request, instance, plugin_options)
    validate_include_purchase_orders_in_operator_report_is_staff_only(
        request, instance, plugin_options
    )
    validate_limit_decrease_policy_is_staff_only(request, instance, plugin_options)


def validate_expiration_reminders_is_staff_only(request, instance, plugin_options):
    """Reject a request not acting as staff setting or changing
    resource_expiration_reminders. The schedule decides how often the offering's
    users get mail, so only staff may set it. Unset and empty both mean the
    default schedule."""
    key = "resource_expiration_reminders"
    if has_staff_access(request) or key not in plugin_options:
        return
    old_value = instance.plugin_options.get(key) if instance else None
    if (old_value or []) != (plugin_options[key] or []):
        raise rf_exceptions.ValidationError(
            {"plugin_options": _("Only staff can change the expiration reminders.")}
        )


def validate_limit_decrease_policy_is_staff_only(request, instance, plugin_options):
    """Reject a request not acting as staff setting or changing
    limit_decrease_policy. Whether a lowered prepaid limit is credited or moves
    the end date decides what the provider refunds, so only staff may set it."""
    key = "limit_decrease_policy"
    if has_staff_access(request) or key not in plugin_options:
        return
    old_value = instance.plugin_options.get(key) if instance else None
    if (old_value or None) != (plugin_options[key] or None):
        raise rf_exceptions.ValidationError(
            {
                "plugin_options": _(
                    "Only staff can change what a lowered prepaid limit does."
                )
            }
        )


def validate_role_names(value, scope_models, scopes_label):
    """Reject any name that is not an active role scoped to one of scope_models.

    A role name is only meaningful where the option resolves it, so each option
    passes the models it resolves names on and a label naming them in the error.
    """
    if not value:
        return value
    content_types = [ContentType.objects.get_for_model(model) for model in scope_models]
    existing = set(
        permission_models.Role.objects.filter(
            name__in=value,
            is_active=True,
            content_type__in=content_types,
        ).values_list("name", flat=True)
    )
    invalid = [name for name in value if name not in existing]
    if invalid:
        raise rf_exceptions.ValidationError(
            _("The following are not valid %(scopes)s roles: %(names)s")
            % {"scopes": scopes_label, "names": ", ".join(invalid)}
        )
    return value


def validate_project_or_customer_role_names(value):
    """Shared by the restricted_to_roles / auto_approve_for_roles options."""
    return validate_role_names(
        value,
        [structure_models.Project, structure_models.Customer],
        _("project or organization"),
    )


def validate_provider_role_names(value):
    """Used by the order_notification_roles option, whose names are resolved on
    the provider organization and on the offering itself."""
    return validate_role_names(
        value,
        [structure_models.Customer, models.Offering],
        _("organization or offering"),
    )


class ExpirationRemindersField(serializers.ListField):
    """Validates new schedules only. The frontend sends the stored plugin options
    back with unrelated changes, and a stored schedule may predate this check."""

    child = serializers.IntegerField(
        min_value=1, max_value=MAX_EXPIRATION_REMINDER_DAYS
    )

    def run_validation(self, data=serializers.empty):
        # Skips the field validators too, which assume a list.
        stored = getattr(self.root.instance, "plugin_options", None) or {}
        if data is not serializers.empty and data == stored.get(self.field_name):
            return data
        return super().run_validation(data)

    def to_representation(self, value):
        return value


class LifecyclePluginOptionsSerializer(serializers.Serializer):
    auto_approve_remote_orders = serializers.BooleanField(
        required=False,
        help_text="If set to True, an order can be processed without approval",
    )

    resource_expiration_threshold = serializers.IntegerField(
        required=False,
        default=30,
        help_text="Resource expiration threshold in days.",
    )

    resource_expiration_reminders = ExpirationRemindersField(
        required=False,
        max_length=MAX_EXPIRATION_REMINDERS,
        allow_empty=True,
        help_text="Days before a resource's end date on which its users are "
        "reminded, by email and on the dashboard. When empty or unset, the email "
        "goes out 7 days and 1 day before the end, and the dashboard follows "
        "USER_ACTIONS_DEFAULT_EXPIRATION_REMINDERS. Only staff can change it.",
    )

    service_provider_can_create_offering_user = serializers.BooleanField(
        required=False, help_text="Service provider can create offering user"
    )

    uses_robot_accounts = serializers.BooleanField(
        required=False,
        help_text=(
            "This offering's identity model is per-resource robot accounts "
            "rather than automatic offering users. Unset means false. Cannot "
            "be combined with service_provider_can_create_offering_user. Does "
            "not block creating robot accounts on offerings that use offering users."
        ),
    )

    offering_user_auto_deletion = serializers.BooleanField(
        required=False,
        default=False,
        help_text="If set to True, offering users will be automatically marked "
        "for deletion by the cleanup task when users lose project access. "
        "If False (default), deletion must be triggered manually by the service provider.",
    )

    max_resource_termination_offset_in_days = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text="Maximum resource termination offset in days",
    )
    default_resource_termination_offset_in_days = serializers.IntegerField(
        required=False,
        min_value=0,
        help_text="If set, it will be used as a default resource termination offset in days",
    )
    is_resource_termination_date_required = serializers.BooleanField(
        required=False,
        help_text="If set to True, resource termination date is required",
    )
    latest_date_for_resource_termination = serializers.CharField(
        required=False,
        help_text="If set, it will be used as a latest date for resource termination. Format: YYYY-MM-DD",
    )
    auto_approve_in_service_provider_projects = serializers.BooleanField(
        required=False,
        help_text="Skip approval of public offering belonging to the same organization under which the request is done",
    )
    disable_autoapprove = serializers.BooleanField(
        required=False,
        help_text="If set to True, orders for this offering will always require manual consumer approval, overriding every other consumer-side auto-approve mechanism (auto_approve_in_service_provider_projects, auto_approve_for_roles, project auto-approval rules, and the ORDER.APPROVE permission). Termination orders, staff users and provider approval are not affected",
    )
    supports_downscaling = serializers.BooleanField(
        required=False,
        help_text="If set to True, it will be possible to downscale resources",
    )
    supports_pausing = serializers.BooleanField(
        required=False,
        help_text="If set to True, it will be possible to pause resources",
    )
    disable_grace_period = serializers.BooleanField(
        required=False,
        help_text="Deprecated. If set to True, and grace_period_days is unset, "
        "this offering's resources ignore the project grace period and are "
        "terminated on the project end date. Prefer grace_period_days: 0. "
        "Only staff can change this option.",
    )
    grace_period_days = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        help_text="Days after a project or resource end date before this "
        "offering's resources are terminated. Unset inherits the organization "
        "and project grace period for the project end date, and keeps a "
        "resource's own end date a hard stop. 0 terminates on the raw end "
        "date. A value above 0 is that many days past either end date and "
        "overrides the organization and project length. Null clears the "
        "setting so the offering inherits again. Only staff can change it.",
    )
    action_on_usage_limit = serializers.ChoiceField(
        choices=UsageLimitAction.CHOICES,
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="If set to 'pause' or 'downscale', resources are automatically "
        "paused or downscaled when reported usage in the current period reaches a "
        "component's limit_amount, and the restriction is lifted when usage drops "
        "below the limit again (e.g. a new billing period or a raised limit).",
    )
    minimal_team_count_for_provisioning = serializers.IntegerField(
        required=False,
        help_text="Minimal team count required for provisioning of resources",
        min_value=1,
    )
    maximal_resource_count_per_project = serializers.IntegerField(
        required=False,
        help_text="Maximal number of offering resources allowed per project",
    )
    unique_resource_per_attribute = serializers.CharField(
        required=False,
        help_text="Attribute name to enforce uniqueness per value. "
        "E.g., 'storage_data_type' ensures only one resource per storage type per project.",
    )
    required_team_role_for_provisioning = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="Required user role in a project for provisioning of resources",
    )
    restricted_to_roles = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True,
        help_text="List of project or organization role names (e.g. "
        "'PROJECT.MANAGER') allowed to view and order this offering. When set, the "
        "offering is hidden from the catalog for other users and they cannot create "
        "orders for it. Whether their orders skip consumer review still depends on "
        "the role having the order-approval permission.",
    )
    auto_approve_for_roles = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True,
        help_text="List of project or organization role names (e.g. "
        "'PROJECT.MANAGER') whose orders skip consumer review for this offering. "
        "The creator must hold the role on the target project or its organization. "
        "Independent of restricted_to_roles (which governs visibility/ordering) and "
        "of the ORDER.APPROVE permission. Provider review and purchase-order "
        "requirements still apply. Only staff can change this option.",
    )
    enable_purchase_order_upload = serializers.BooleanField(
        required=False,
        help_text="If set to True, users will be able to upload purchase orders.",
    )
    require_purchase_order_upload = serializers.BooleanField(
        required=False,
        help_text="If set to True, users will be required to upload purchase orders.",
    )
    include_purchase_orders_in_operator_report = serializers.BooleanField(
        required=False,
        help_text="If set to True, the weekly operator report lists this offering's "
        "orders with a purchase order and attaches the documents. Only staff can "
        "change this option.",
    )
    conceal_billing_data = serializers.BooleanField(
        required=False,
        help_text="If set to True, pricing and components tab would be concealed.",
    )
    create_orders_on_resource_option_change = serializers.BooleanField(
        required=False,
        help_text="If set to True, create orders when options of related resources are changed.",
    )
    enable_resource_end_date_change_requests = serializers.BooleanField(
        required=False,
        help_text="If set to True, users with RESOURCE.REQUEST_END_DATE_CHANGE "
        "and without RESOURCE.SET_END_DATE can request an end date change, and "
        "holders of RESOURCE.SET_END_DATE approve or "
        "reject. Approval writes the date directly; no order is created. "
        "Requests are published as events so an external approval system can "
        "decide instead. Not applicable to prepaid offerings, which extend "
        "through renewal instead.",
    )
    enable_resource_limit_change_requests = serializers.BooleanField(
        required=False,
        help_text="If set to True, users with RESOURCE.REQUEST_LIMITS_CHANGE who "
        "cannot change resource limits directly (RESOURCE.SET_LIMITS together "
        "with ORDER.CREATE) can request a limit change, and holders of "
        "RESOURCE.SET_LIMITS approve or reject. "
        "Approval submits an update order for the requested limits.",
    )
    enable_resource_projects = serializers.BooleanField(
        required=False,
        help_text="Enable sub-project management within resources.",
    )
    enable_membership_sync_status = serializers.BooleanField(
        required=False,
        help_text=(
            "Enable per-member sync status reporting by the site agent: "
            "team views show whether each role grant has propagated to "
            "the provider backend, and providers can trigger a resync."
        ),
    )
    enable_scim_entitlements = serializers.BooleanField(
        required=False,
        help_text=(
            "Include this offering in outbound SCIM user entitlement sync. "
            "Login hosts are read from scim_login_nodes. When unset or false, "
            "this offering is not pushed to the remote SCIM service even if "
            "SCIM_MEMBERSHIP_SYNC_ENABLED is on."
        ),
    )
    scim_login_nodes = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True,
        help_text=(
            "Bare hostnames of login nodes included in outbound SCIM "
            "entitlements when enable_scim_entitlements is set. Each entry is "
            "a DNS hostname only (for example login.example.org): stored "
            "lowercased, with no ssh:// URL, user@host, or host:port. These "
            "are not access links and do not appear in the resource access "
            "dropdown."
        ),
    )
    scim_login_port = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        max_value=65535,
        help_text=(
            "SSH port clients should use for every host in scim_login_nodes. "
            "When unset, clients use port 22. Outbound SCIM entitlements "
            "carry the hostname only and ignore this value."
        ),
    )
    _scim_login_node_validator = DomainNameValidator()
    enable_resource_access_subnets = serializers.BooleanField(
        required=False,
        help_text="If set to True, an Access subnets tab is shown on resource "
        "detail pages, letting consumers curate the IPs allowed to reach the "
        "backend entity. The list is advisory data for external firewalls.",
    )
    conceal_subnet_restricted_resources = serializers.BooleanField(
        required=False,
        help_text="If set to True, a resource of this offering that has access "
        "subnets is hidden from the consumer API unless the caller's IP is in the "
        "resource's allow-list. Staff and support are exempt; resources without "
        "any subnet stay visible.",
    )
    resource_projects_limit_policy = serializers.ChoiceField(
        choices=["none", "per_project", "aggregate"],
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="How parent resource limits are enforced on child resource "
        "projects: 'none' (accepted as-is, default), 'per_project' (each resource "
        "project limit must be within the parent resource limit), or 'aggregate' "
        "(the sum of all resource project limits must be within the parent limit).",
    )
    limit_decrease_policy = serializers.ChoiceField(
        choices=LimitDecreasePolicies.CHOICES,
        required=False,
        allow_null=True,
        help_text="What lowering a prepaid limit outside a renewal does with the "
        "value already paid for the rest of the term: 'credit' (the difference is "
        "credited for the calendar months left, a partial month as the fraction of "
        "its own days, default) or 'stretch_paid_term' (nothing is "
        "credited and the end date moves out: the days left x the old limit / "
        "the new limit, from the day the new limits apply, at most by the "
        "components' maximum renewal duration). Staff only.",
    )
    renewal_limit_decrease_policy = serializers.ChoiceField(
        choices=RenewalLimitDecreasePolicies.CHOICES,
        required=False,
        allow_null=True,
        help_text="What a renewal that only lowers prepaid limits does with the "
        "value already paid for the rest of the current term: 'no_credit' (the "
        "lower limits apply at once and the extension starts at the current end "
        "date, default) or 'stretch_paid_term' (the value is spread over the "
        "lower limits, so the paid-up period lasts longer, and the extension "
        "starts when it runs out). Neither refunds or credits anything.",
    )
    auto_ok_resource_projects = serializers.BooleanField(
        required=False,
        help_text=(
            "If set to True, newly-created resource projects are immediately "
            "transitioned from CREATING to OK on save, bypassing the "
            "provider/site-agent reconciliation callback. Use for offerings "
            "that have no external backend to reconcile against."
        ),
    )
    resource_projects_limits_required = serializers.BooleanField(
        required=False,
        help_text=(
            "If set to True, every limit-billing component declared by the "
            "offering must have a value when creating or updating a "
            "resource project. Use this for backends that reject projects "
            "without resource quotas (e.g. the rancher-keycloak-operator's "
            "project-level resourceQuota.limit cap)."
        ),
    )
    create_orders_on_resource_project_change = serializers.BooleanField(
        required=False,
        help_text="If set to True, create orders when resource projects are created, updated or deleted.",
    )
    can_restore_resource = serializers.BooleanField(
        required=False,
        help_text="If set to True, resource can be restored.",
    )
    enable_provider_consumer_messaging = serializers.BooleanField(
        required=False,
        help_text="If set to True, service providers can send messages with attachments to consumers on pending orders, and consumers can respond.",
    )
    notify_about_provider_consumer_messages = serializers.BooleanField(
        required=False,
        help_text="If set to True, send email notifications when providers or consumers exchange messages on pending orders.",
    )
    restrict_deletion_with_active_resources = serializers.BooleanField(
        required=False,
        help_text="If set to True, offering cannot be deleted while it has non-terminated resources.",
    )
    resource_name_pattern = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="Python format string for generating resource names. "
        "Available variables: {customer_name}, {customer_slug}, {project_name}, {project_slug}, "
        "{offering_name}, {offering_slug}, {plan_name}, {counter}, {attributes[KEY]}.",
    )
    resource_slug_template = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="Template for resource slugs, overriding the default 10-character "
        "slugified name. Available variables: {customer_slug}, {project_slug}, "
        "{project_name}, {offering_slug}, {year}, {month}, {counter}, {counter_padded}. "
        "Default: slugified resource name (max 10 characters).",
    )
    resource_slug_max_length = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        max_value=models.RESOURCE_SLUG_MAX_LENGTH,
        help_text="Maximum length of auto-generated resource slugs derived from the "
        "resource name, overriding the default of 10 characters (up to "
        f"{models.RESOURCE_SLUG_MAX_LENGTH}). Ignored when a resource slug template is set.",
    )

    def validate_resource_slug_template(self, value):
        if not value:
            return value

        placeholders = re.findall(r"\{([^}:]+)", value)
        allowed_placeholders = {
            "customer_slug",
            "project_slug",
            "project_name",
            "offering_slug",
            "year",
            "month",
            "counter",
            "counter_padded",
        }
        invalid_placeholders = set(placeholders) - allowed_placeholders
        if invalid_placeholders:
            raise rf_exceptions.ValidationError(
                _("Invalid placeholders: %(invalid)s. Allowed: %(allowed)s")
                % {
                    "invalid": ", ".join(sorted(invalid_placeholders)),
                    "allowed": ", ".join(sorted(allowed_placeholders)),
                }
            )

        test_context = {
            "customer_slug": "test-org",
            "project_slug": "test-project",
            "project_name": "test-project",
            "offering_slug": "test-offering",
            "year": "2026",
            "month": "06",
            "counter": "1",
            "counter_padded": "001",
        }
        try:
            rendered = value.format(**test_context)
        except (KeyError, ValueError) as e:
            raise rf_exceptions.ValidationError(
                _("Invalid template format: %(error)s") % {"error": e}
            )

        # Resource.slug is a SlugField (max_length 50). Reject templates whose
        # slugified output, plus headroom for a uniqueness suffix, would not fit.
        if len(slugify(rendered)) > models.RESOURCE_SLUG_MAX_LENGTH:
            raise rf_exceptions.ValidationError(
                _(
                    "Rendered slug is too long (%(length)s chars); keep it within "
                    "%(max)s characters to leave room for a uniqueness suffix."
                )
                % {
                    "length": len(slugify(rendered)),
                    "max": models.RESOURCE_SLUG_MAX_LENGTH,
                }
            )
        return value

    def validate_restricted_to_roles(self, value):
        return validate_project_or_customer_role_names(value)

    def validate_auto_approve_for_roles(self, value):
        return validate_project_or_customer_role_names(value)

    def validate_scim_login_nodes(self, value):
        """Store bare, lowercased hostnames. A colon would split the SCIM URN."""
        normalized = []
        seen = set()
        for entry in value:
            hostname = entry.strip().lower().rstrip(".")
            if (
                not hostname
                or "://" in hostname
                or any(char in hostname for char in "@:/")
            ):
                raise rf_exceptions.ValidationError(
                    _(
                        "Each login node must be a bare hostname, for example "
                        "login.example.org."
                    )
                )
            try:
                self._scim_login_node_validator(hostname)
            except ValidationError:
                raise rf_exceptions.ValidationError(
                    _(
                        "Each login node must be a bare hostname, for example "
                        "login.example.org."
                    )
                )
            if hostname in seen:
                continue
            seen.add(hostname)
            normalized.append(hostname)
        return normalized

    def validate_latest_date_for_resource_termination(self, value):
        try:
            datetime.datetime.strptime(value, "%Y-%m-%d")
        except (TypeError, ValueError):
            raise rf_exceptions.ValidationError(
                _("Invalid date format. Use YYYY-MM-DD.")
            )
        return value

    def validate(self, attrs):
        """Refuse end date change requests on a prepaid offering up front.

        utils.offering_allows_end_date_change_requests ignores the option for
        prepaid offerings, so without this the switch saves and then does
        nothing, which reads as a bug. Prepaid resources extend through renewal,
        whose duration bounds and upfront charge an arbitrary date would bypass.

        Only the offering being edited can be inspected here — components arrive
        through their own endpoints — so a prepaid component added later still
        leaves the option set but inert. Approval re-checks the same gate, so
        nothing slips through on that route.
        """
        attrs = super().validate(attrs)
        if not attrs.get("enable_resource_end_date_change_requests"):
            return attrs

        offering = getattr(self.root, "instance", None)
        if (
            offering is not None
            and getattr(offering, "pk", None)
            and offering.components.filter(is_prepaid=True).exists()
        ):
            raise rf_exceptions.ValidationError(
                {
                    "enable_resource_end_date_change_requests": _(
                        "Prepaid offerings extend through renewal, so they "
                        "cannot accept end date change requests."
                    )
                }
            )
        return attrs


class SupportPluginOptionsSerializer(serializers.Serializer):
    enable_issues_for_membership_changes = serializers.BooleanField(
        required=False,
        help_text="Enable issues for membership changes",
    )


class OpenStackPluginOptionsSerializer(serializers.Serializer):
    pre_flight_check_enabled = serializers.BooleanField(
        required=False,
        help_text="Check the tenant's quotas before an instance is ordered",
    )
    default_internal_network_mtu = serializers.IntegerField(
        required=False,
        min_value=68,
        max_value=9000,
        help_text="If set, it will be used as a default MTU for the first network in a tenant",
    )
    max_instances = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Default limit for number of instances in OpenStack tenant",
    )
    max_volumes = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Default limit for number of volumes in OpenStack tenant",
    )
    max_security_groups = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Default limit for number of security groups in OpenStack tenant",
    )
    storage_mode = serializers.ChoiceField(
        required=False,
        choices=["fixed", "dynamic"],
        help_text="Storage mode for OpenStack offering",
    )
    snapshot_size_limit_gb = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Default limit for snapshot size in GB",
    )
    lbaas_enabled = serializers.BooleanField(
        required=False,
        help_text="If True, Octavia LBaaS (load balancers) is intended to be available for tenants from this offering.",
    )
    usage_poll_interval_minutes = serializers.IntegerField(
        required=False,
        min_value=15,
        max_value=1440,
        help_text="Interval in minutes between usage polling for this offering (default: 60)",
    )
    instance_metrics_enabled = serializers.BooleanField(
        required=False,
        help_text="Collect custom metrics of the instances in tenants of this "
        "offering and show them to their projects.",
    )
    instance_metrics = serializers.ListField(
        child=serializers.ChoiceField(
            choices=INSTANCE_METRIC_KEYS + VOLUME_METRIC_KEYS
        ),
        required=False,
        allow_empty=True,
        help_text="Instance and volume metrics shown to projects; empty shows "
        "all of them.",
    )
    instance_metrics_poll_interval_minutes = serializers.IntegerField(
        required=False,
        min_value=5,
        max_value=1440,
        help_text="Minutes between custom metrics polls of each instance in "
        "tenants of this offering (default: 360).",
    )
    billing_source = serializers.ChoiceField(
        required=False,
        choices=["quota", "placement"],
        help_text="Source for OpenStack instance compute ComponentUsage: "
        "'quota' (flavor-derived Nova quota, default) or 'placement' "
        "(Placement allocations; also bills VGPU/PCI/custom resource classes).",
    )
    bill_inactive_instances = serializers.BooleanField(
        required=False,
        help_text="Bill the cores, RAM and other compute of instances that are "
        "not running (SHUTOFF, SUSPENDED, SHELVED, SHELVED_OFFLOADED) under "
        "usage-based billing (default: true). Storage is billed either way.",
    )


# Shared validator for POSIX path-like values (login shell, home directory and
# its offering-level prefix). These sync to LDAP/GLAuth and are consumed by site
# agents in a root context, so restrict them to safe absolute paths — no spaces,
# shell metacharacters, control characters or path traversal. ``fullmatch`` (not
# ``match``) is required: with ``$`` Python would still accept a trailing newline.
def merge_account_options(current: dict | None, changes: dict) -> dict:
    """Apply account-setting changes key by key.

    As an offering's plugin options are updated: an omitted key is kept, and a
    blank value removes the setting so that it is inherited again.
    """
    options = dict(current or {})
    for key, value in changes.items():
        if value == "":
            options.pop(key, None)
        else:
            options[key] = value
    return options


class HeappePluginOptionsSerializer(serializers.Serializer):
    heappe_cluster_id = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE cluster id",
    )
    heappe_local_base_path = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE local base path",
    )
    heappe_url = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE url",
    )
    heappe_username = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE username",
    )
    heappe_identifier = serializers.CharField(
        required=False,
        # Homeport submits an empty string when the field is cleared.
        allow_blank=True,
        allow_null=True,
        help_text="Identifier of the HEAppE instance this offering targets, "
        "e.g. 'it4i-heappe-prod'. Lets providers with multiple HEAppE "
        "deployments disambiguate which one a given offering uses.",
    )
    scratch_project_directory = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE scratch project directory",
    )
    project_permanent_directory = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE project permanent directory",
    )


class GLAuthPluginOptionsSerializer(serializers.Serializer):
    enable_posix_account = serializers.BooleanField(
        required=False,
        default=True,
        help_text=(
            "Manage a POSIX/LDAP account (UID, GID, home directory, login "
            "shell and GLAuth exposure) for this offering's users. Disable for "
            "offerings that only need a username."
        ),
    )
    resource_role_map = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        default=dict,
        help_text=(
            "Mapping of Waldur role names (on Resource scope) to "
            "emitted role tokens used in group name rendering. Roles "
            "outside the map are skipped. Example: "
            '{"PI": "admin", "Member": "member"}.'
        ),
    )
    resource_project_role_map = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        default=dict,
        help_text=(
            "Mapping of Waldur role names (on ResourceProject scope) to "
            "emitted role tokens. Same semantics as resource_role_map."
        ),
    )
    resource_role_group_template = serializers.CharField(
        required=False,
        default="${resource_slug}_${role_name}",
        help_text=(
            "string.Template for resource-scope role group names. "
            "Variables: ${role_name}, ${resource_slug}, ${customer_slug}, ${project_slug}."
        ),
    )
    resource_project_role_group_template = serializers.CharField(
        required=False,
        default="${resource_slug}_${rp_uuid_short}_${role_name}",
        help_text=(
            "string.Template for resource-project-scope role group "
            "names. Adds ${rp_uuid}, ${rp_uuid_short}, ${project_name} "
            "to the variables available for resource-scope templates."
        ),
    )
    uid_source = serializers.ChoiceField(
        required=False,
        default="pool",
        choices=["pool", "user_attribute"],
        help_text=(
            "Where each offering user's UID comes from: allocated from the "
            "POSIX ID pool (default), or taken from the user's uid_number "
            "attribute (e.g. an OIDC claim). Pair 'user_attribute' with a "
            "GID-only pool to avoid UID collisions."
        ),
    )
    gid_source = serializers.ChoiceField(
        required=False,
        default="pool",
        choices=["pool", "user_attribute"],
        help_text=(
            "Where each offering user's primary GID comes from: the POSIX ID "
            "pool (default), or the user's primary_gid attribute."
        ),
    )
    emit_display_name = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Emit the user's full name as a GLAuth displayName custom "
            "attribute (rendered to LDAP displayName)."
        ),
    )
    emit_waldur_username = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Emit the Waldur username as a GLAuth waldurUsername custom "
            "attribute, alongside the generated POSIX login name."
        ),
    )


class RancherPluginOptionsSerializer(serializers.Serializer):
    deployment_mode = serializers.ChoiceField(
        required=False,
        choices=[DEPLOYMENT_MODE_SELF_MANAGED, DEPLOYMENT_MODE_MANAGED],
        help_text="Rancher deployment mode",
    )
    flavors_regex = serializers.CharField(
        required=False, help_text="Regular expression to limit flavors list"
    )
    openstack_offering_uuid_list = serializers.ListSerializer(
        child=serializers.CharField(validators=[core_utils.validate_uuid]),
        required=False,
        help_text="List of UUID of OpenStack offerings where tenant can be created",
    )
    managed_rancher_server_flavor_name = serializers.CharField(
        required=False,
        help_text="Flavor name for managed Rancher server instances",
    )
    managed_rancher_server_system_volume_size_gb = serializers.IntegerField(
        required=False,
        help_text="System volume size in GB for managed Rancher server",
    )
    managed_rancher_server_system_volume_type_name = serializers.CharField(
        required=False,
        help_text="System volume type name for managed Rancher server",
    )
    managed_rancher_server_data_volume_size_gb = serializers.IntegerField(
        required=False,
        help_text="Data volume size in GB for managed Rancher server",
    )
    managed_rancher_server_data_volume_type_name = serializers.CharField(
        required=False,
        help_text="Data volume type name for managed Rancher server",
    )
    managed_rancher_worker_system_volume_size_gb = serializers.IntegerField(
        required=False,
        help_text="System volume size in GB for managed Rancher worker nodes",
    )
    managed_rancher_worker_system_volume_type_name = serializers.CharField(
        required=False,
        help_text="System volume type name for managed Rancher worker nodes",
    )
    managed_rancher_load_balancer_flavor_name = serializers.CharField(
        required=False,
        help_text="Flavor name for managed Rancher load balancer",
    )
    managed_rancher_load_balancer_system_volume_size_gb = serializers.IntegerField(
        required=False,
        help_text="System volume size in GB for managed Rancher load balancer",
    )
    managed_rancher_load_balancer_system_volume_type_name = serializers.CharField(
        required=False,
        help_text="System volume type name for managed Rancher load balancer",
    )
    managed_rancher_load_balancer_data_volume_size_gb = serializers.IntegerField(
        required=False,
        help_text="Data volume size in GB for managed Rancher load balancer",
    )
    managed_rancher_load_balancer_data_volume_type_name = serializers.CharField(
        required=False,
        help_text="Data volume type name for managed Rancher load balancer",
    )
    managed_rancher_tenant_max_cpu = serializers.IntegerField(
        help_text=_("Max number of vCPUs for tenants"),
        required=False,
    )
    managed_rancher_tenant_max_ram = serializers.IntegerField(
        help_text=_("Max number of RAM for tenants (GB)"),
        required=False,
    )
    managed_rancher_tenant_max_disk = serializers.IntegerField(
        help_text=_("Max size of disk space for tenants (GB)"),
        required=False,
    )


class AgentPluginOptionsSerializer(serializers.Serializer):
    account_name_generation_policy = serializers.ChoiceField(
        required=False,
        choices=[None, "project_slug"],
        help_text="Slurm account name generation policy",
        default=None,
        allow_null=True,
    )
    enable_display_of_order_actions_for_service_provider = serializers.BooleanField(
        required=False,
        help_text="Enable display of order actions for service provider",
        default=True,
    )
    slurm_periodic_policy_enabled = serializers.BooleanField(
        required=False,
        help_text="Enable SLURM periodic usage policy configuration. "
        "When enabled, allows configuring QoS-based threshold enforcement, "
        "carryover logic, and fairshare decay for site-agent managed SLURM offerings.",
        default=False,
    )
    slurm_maintenance_sync_enabled = serializers.BooleanField(
        required=False,
        default=False,
        help_text="When enabled, the site agent turns published maintenance "
        "announcements for this offering into Slurm MAINT reservations "
        "(full outage: all nodes; partial outage: the named partitions), so the "
        "scheduler holds back jobs that would run into them, and imports "
        "maintenance reservations made on the cluster as draft announcements.",
    )
    enforce_qos = serializers.BooleanField(
        required=False,
        default=False,
        help_text="When enabled, the site agent enforces the offering's QoS "
        "selection by granting the chosen QoS on the SLURM association "
        "(QosLevel/DefaultQOS). When disabled (default), QoS is informational "
        "only — profiles are shown and the selection is recorded on the "
        "resource, but the agent does not touch SLURM QoS. The agent config "
        "may override this per deployment.",
    )
    enable_s3_browser = serializers.BooleanField(
        required=False,
        help_text="Lets consumers browse, download from and manage the buckets "
        "of an S3 resource in HomePort, through one of its API keys. "
        "Mastermind signs the S3 calls itself, so it must reach the resource's "
        "s3_endpoint, and staff must list that host in "
        "S3_BROWSER_ALLOWED_ENDPOINTS.",
    )
    s3_browser_flavor = serializers.ChoiceField(
        choices=S3BrowserFlavors.CHOICES,
        required=False,
        help_text="The kind of S3 gateway behind the resources, which decides "
        "what the bucket browser reads and shows: bucket sizes only on Ceph, "
        "and on Garage none of the versioning, ACL, policy, lock, encryption or "
        "tag details it does not implement. 'generic' (the default) asks for "
        "every detail and hides those the gateway refuses.",
    )
    enable_api_key_provisioning = serializers.BooleanField(
        required=False,
        help_text="Declares that the site agent can govern resource API keys "
        "one by one: request, assign, limit, pause, resume and delete them. "
        "Without it a resource's keys can only be revealed and rotated. Nothing "
        "checks the claim: turn it on only if the agent's backend supports "
        "per-key commands (such as the Envoy AI Gateway); on one that does not "
        "(such as Ceph S3) every such command errs.",
    )
    # Neither has a default: an update that leaves one out keeps what is stored,
    # and an absent one reads as its documented default.
    api_key_limits = serializers.BooleanField(
        required=False,
        help_text="Lets consumers set spending limits on API keys one by one. "
        "On unless set to false; needs enable_api_key_provisioning. Turned off, "
        "no new key limit is accepted, and limits keys already hold stay until "
        "cleared.",
    )
    api_key_daily_usage = serializers.BooleanField(
        required=False,
        help_text="Declares that the site agent reports each API key's usage per "
        "day. Only then are keys offered the day and week periods, and the "
        "quarter and year, that a component offers to resources; month, and total "
        "where the component offers it, are offered without it, as they need no "
        "usage per day. Off unless set; needs enable_api_key_provisioning. Nothing "
        "checks the claim: turn it on only if the agent reports per-key daily "
        "usage, or those limits are never reached.",
    )


class OfferingResourceDisplayOptionsSerializer(serializers.Serializer):
    highlight_backend_id_display = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Defines if backend_id should be shown more prominently by the UI",
    )
    backend_id_display_label = serializers.CharField(
        required=False,
        default="Backend ID",
        allow_blank=True,
        help_text="Label used by UI for showing value of the backend_id",
    )
    require_effective_id_for_highlighted_display = serializers.BooleanField(
        required=False,
        default=False,
        help_text="If set to True, highlighted backend ID display is only shown "
        "when the resource has an effective_id.",
    )
    expose_inference_playground = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Show an in-browser inference playground action for resources "
        "of this offering (for offerings whose resources expose an "
        "OpenAI-compatible endpoint).",
    )
    disabled_resource_actions = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="List of disabled marketplace resource actions for this offering.",
    )
    show_ssh_key_loss_warning = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Show a warning about unrecoverable loss of the SSH "
        "private key on the OpenStack instance order form.",
    )
    hide_api_keys_tab = serializers.BooleanField(
        required=False,
        help_text="Hide the API keys tab on resources of this offering.",
    )
    display_prepaid_limits_as_total = serializers.BooleanField(
        required=False,
        help_text="If set to True, the UI shows each prepaid component as the "
        "total for the whole subscription (the monthly amount times the months "
        "ordered) instead of a monthly amount, and the resource's limit_usage "
        "sums its usage over the whole subscription. Ordering and billing do "
        "not change.",
    )
    show_order_period_totals = serializers.BooleanField(
        required=False,
        help_text="If set to True, the UI can show each limit-based component of "
        "a resource for the whole order period: the usage summed since the "
        "resource was created against the current limit times the months of "
        "the order. Ordering, billing and enforcement do not change.",
    )

    def validate_disabled_resource_actions(self, value):
        valid_actions = [choice[0] for choice in ResourceAction.CHOICES]
        for action in value:
            if action not in valid_actions:
                raise rf_exceptions.ValidationError(
                    _("Invalid action: %s. Valid actions are: %s")
                    % (action, ", ".join(valid_actions))
                )
        return value


class FirecrestPluginOptionsSerializer(serializers.Serializer):
    # BackendURLValidator, not URLField: FirecREST commonly sits next to
    # Waldur under a single-label service name (http://firecrest:5000).
    firecrest_api_url = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        validators=[BackendURLValidator(schemes=["http", "https"])],
        help_text="FirecREST v2 API URL users of this SLURM offering work through "
        "(jobs, files, cluster status). Must also be listed in the "
        "FIRECREST_ALLOWED_API_URLS setting. Leave empty to run no jobs through "
        "Waldur; with a slurm-monitor URL the workspace is then read-only.",
    )
    firecrest_system_name = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="Name of the cluster in FirecREST's systems list.",
    )
    slurm_monitor_api_url = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        validators=[BackendURLValidator(schemes=["http", "https"])],
        help_text="slurm-monitor API URL (ending in /api/v2) with the cluster's "
        "per-job samples (GPU, CPU, memory over time). Must also be listed in the "
        "SLURM_MONITOR_ALLOWED_API_URLS setting. Leave empty to hide job performance. "
        "Without FirecREST, the allocations get a read-only workspace from it: "
        "jobs, their performance, job statistics and software.",
    )
    slurm_monitor_cluster_name = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="Name of the cluster in slurm-monitor (Sonar's cluster name).",
    )


class ScriptPluginOptionsSerializer(serializers.Serializer):
    auto_approve_marketplace_script = serializers.BooleanField(
        required=False,
        default=True,
        help_text="If set to False, all orders require manual provider approval, including for service provider owners and staff",
    )


class AccountOptionsSerializer(serializers.Serializer):
    """Account settings, set on an offering or on its service provider.

    Offerings carry them in ``plugin_options`` and service providers in
    ``account_options``, under the same keys; this one serializer validates
    both, so a setting is declared once and means the same on either. An
    offering's value wins, then its provider's, then the built-in default, and
    ``Offering.account_settings`` reports what each resolves to.

    No field has a default: an absent key means "inherit", and a declared
    default would be written into every record saved through the API,
    shadowing the value it is meant to fall back to. A blank value removes the
    record's own setting.
    """

    account_scope = serializers.ChoiceField(
        required=False,
        allow_blank=True,
        choices=AccountScopes.CHOICES,
        help_text=(
            "Where accounts are held: 'offering' keeps one account per offering "
            "(the historical behavior); 'provider' shares one account per user "
            "across the provider's offerings."
        ),
    )
    username_generation_policy = serializers.ChoiceField(
        required=False,
        allow_blank=True,
        choices=[option.value for option in UsernameGenerationPolicy],
        help_text="How the usernames of offering users are generated.",
    )
    username_anonymized_prefix = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Prefix for anonymized usernames; the name is the prefix followed by "
            "the account's POSIX UID."
        ),
    )
    homedir_prefix = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Prefix of each account's home directory; the username follows.",
    )
    login_shell = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Login shell assigned to GLAuth/LDAP accounts.",
    )

    def validate_homedir_prefix(self, value):
        # Concatenated with the username into each account's homeDir and synced
        # to GLAuth/LDAP, so it must be a safe absolute path (no traversal).
        return validate_posix_path(value, "Home directory prefix")

    def validate_login_shell(self, value):
        # Assigned as each account's loginShell and synced to GLAuth/LDAP, so it
        # must be a safe absolute path (same rule as the per-user override).
        return validate_posix_path(value, "Login shell")


class ProviderAccountOptionsSerializer(AccountOptionsSerializer):
    """A service provider's account options: the shared settings plus its own."""

    project_groups_enabled = serializers.BooleanField(
        required=False,
        help_text=(
            "Give every project with a resource on this provider's offerings one "
            "POSIX group, with a GID from the provider's POSIX ID pool (its group "
            "GID range when set). Turning it on also creates the groups of "
            "projects already using the provider."
        ),
    )


class InheritedAccountSettingSerializer(serializers.Serializer):
    value = serializers.CharField(help_text="The value the setting resolves to.")
    source = serializers.ChoiceField(
        choices=AccountSettingSources.CHOICES,
        help_text=(
            "Where the value comes from: the offering's own plugin option, the "
            "service provider's account options, or the built-in default."
        ),
    )


class AccountSettingSerializer(InheritedAccountSettingSerializer):
    inherited = InheritedAccountSettingSerializer(
        help_text=(
            "What the setting resolves to without the offering's own value: the "
            "service provider's, else the built-in default. Removing the "
            "offering's override leads to it."
        )
    )


class OfferingAccountSettingsSerializer(serializers.Serializer):
    """Effective account settings of an offering, each with its source."""

    account_scope = AccountSettingSerializer()
    username_generation_policy = AccountSettingSerializer()
    username_anonymized_prefix = AccountSettingSerializer()
    homedir_prefix = AccountSettingSerializer()
    login_shell = AccountSettingSerializer()


class AccountOptionsChangeSerializer(serializers.Serializer):
    account_options = ProviderAccountOptionsSerializer(
        help_text=(
            "Changes to the provider's account options, merged into the current "
            "ones key by key; a blank value removes a setting."
        )
    )


class AccountSettingChangeSerializer(serializers.Serializer):
    before = InheritedAccountSettingSerializer()
    after = InheritedAccountSettingSerializer()


class AccountSettingChangesSerializer(serializers.Serializer):
    account_scope = AccountSettingChangeSerializer()
    username_generation_policy = AccountSettingChangeSerializer()
    username_anonymized_prefix = AccountSettingChangeSerializer()
    homedir_prefix = AccountSettingChangeSerializer()
    login_shell = AccountSettingChangeSerializer()


class AccountExampleSerializer(serializers.Serializer):
    username = serializers.CharField(
        allow_blank=True,
        help_text=(
            "The username a person new to the offering would get; placeholders "
            "in angle brackets stand for the person's own values."
        ),
    )
    home_directory = serializers.CharField(allow_blank=True)
    login_shell = serializers.CharField(allow_blank=True)


class AccountRenameSerializer(serializers.Serializer):
    username = serializers.CharField(allow_blank=True)
    new_username = serializers.CharField(
        allow_blank=True,
        allow_null=True,
        help_text="Null when the rename would first allocate a POSIX UID.",
    )
    home_directory = serializers.CharField(allow_blank=True)
    new_home_directory = serializers.CharField(allow_blank=True)


class OfferingAccountPreviewSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()
    settings = AccountSettingChangesSerializer()
    changed = serializers.ListField(child=serializers.CharField())
    example = AccountExampleSerializer()
    renames = AccountRenameSerializer(many=True)
    provider_accounts_kept = serializers.IntegerField(
        help_text="Provider accounts that keep their username and POSIX values."
    )
    accounts_keeping_home_or_shell = serializers.IntegerField(
        help_text=(
            "Existing accounts that keep their home directory and login shell; "
            "the change applies to accounts created afterwards."
        )
    )


class AccountOptionsVersionsSerializer(serializers.Serializer):
    current = ProviderAccountOptionsSerializer()
    proposed = ProviderAccountOptionsSerializer()


class AccountOptionsPreviewSerializer(serializers.Serializer):
    account_options = AccountOptionsVersionsSerializer()
    warnings = serializers.ListField(
        child=serializers.CharField(),
        help_text=_("Things to settle before saving, e.g. a missing group range."),
    )
    offerings = OfferingAccountPreviewSerializer(many=True)
    renamed = serializers.IntegerField()
    provider_accounts_kept = serializers.IntegerField()
    accounts_keeping_home_or_shell = serializers.IntegerField()
    username_conflicts = serializers.IntegerField(
        help_text=(
            "People whose usernames disagree across offerings. Non-zero blocks "
            "switching to per service provider accounts."
        )
    )


class MergedPluginOptionsSerializer(
    AccountOptionsSerializer,
    LifecyclePluginOptionsSerializer,
    OpenStackPluginOptionsSerializer,
    HeappePluginOptionsSerializer,
    GLAuthPluginOptionsSerializer,
    SupportPluginOptionsSerializer,
    RancherPluginOptionsSerializer,
    AgentPluginOptionsSerializer,
    FirecrestPluginOptionsSerializer,
    ScriptPluginOptionsSerializer,
    OfferingResourceDisplayOptionsSerializer,
):
    pass


class HeappeSecretOptionsSerializer(serializers.Serializer):
    heappe_cluster_password = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE cluster password",
    )
    heappe_password = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text="HEAppE password",
    )


class IPMappingSerializer(serializers.Serializer):
    floating_ip = serializers.CharField(help_text="Floating IP")
    external_ip = serializers.CharField(help_text="External IP")


class OpenstackSecretOptionsSerializer(serializers.Serializer):
    ipv4_external_ip_mapping = IPMappingSerializer(
        required=False,
        help_text="OpenStack IPv4 external IP mapping",
        many=True,
    )
    openstack_api_tls_certificate = serializers.CharField(
        allow_blank=True,
        required=False,
        validators=[core_validators.validate_x509_certificate],
        help_text="TLS certificate for OpenStack API connection verification",
    )
    dns_nameservers = serializers.ListField(
        child=serializers.CharField(),
        help_text=_(
            "Default value for new subnets DNS name servers. Should be defined as list."
        ),
        required=False,
    )


class GLAuthSecretOptionsSerializer(serializers.Serializer):
    shared_user_password = serializers.CharField(
        required=False, help_text="GLAuth shared user password"
    )


class SupportSecretOptionsSerializer(serializers.Serializer):
    template_confirmation_comment = serializers.CharField(
        required=False, help_text="Template confirmation comment"
    )


class ScriptEnvVarSerializer(serializers.Serializer):
    name = serializers.CharField()
    value = serializers.CharField(allow_blank=True)


class ScriptSecretOptionsSerializer(serializers.Serializer):
    language = serializers.CharField(
        required=False, help_text="Script language: Python or Bash"
    )
    environ = ScriptEnvVarSerializer(
        many=True, required=False, help_text="Script environment variables"
    )
    create = serializers.CharField(
        required=False, help_text="Script for resource creation"
    )
    terminate = serializers.CharField(
        required=False, help_text="Script for resource termination"
    )
    update = serializers.CharField(
        required=False, help_text="Script for resource update"
    )
    pull = serializers.CharField(
        required=False, help_text="Script for regular resource pull"
    )
    resource_options_handler = serializers.CharField(
        required=False, help_text="Script run when a resource's options change"
    )


class RemoteServiceSecretOptionsSerializer(serializers.Serializer):
    api_url = serializers.CharField(required=False, help_text="API URL")
    token = serializers.CharField(required=False, help_text="Waldur access token")
    customer_uuid = serializers.CharField(
        validators=[core_utils.validate_uuid],
        required=False,
        help_text="Organization UUID",
    )


class RancherSecretOptionsSerializer(serializers.Serializer):
    backend_url = serializers.CharField(
        max_length=200,
        label=_("Rancher server URL"),
        validators=[BackendURLValidator()],
        required=False,
    )

    username = serializers.CharField(
        max_length=100, label=_("Rancher access key"), required=False
    )

    password = serializers.CharField(
        max_length=100,
        label=_("Rancher secret key"),
        required=False,
    )

    customer_uuid = serializers.CharField(
        validators=[core_utils.validate_uuid],
        required=False,
        help_text="UUID of organization where project can be created",
    )

    cloud_init_template = serializers.CharField(
        required=False,
        help_text="Cloud-init template for Rancher cluster node initialization",
    )

    managed_rancher_load_balancer_cloud_init_template = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Cloud-init template for managed Rancher load balancer initialization",
    )

    vault_host = serializers.CharField(
        help_text=_("Host of the Vault server"),
        required=False,
    )

    vault_port = serializers.IntegerField(
        help_text=_("Port of the Vault server"),
        required=False,
    )
    vault_token = serializers.CharField(
        help_text=_("Token for the Vault server"),
        required=False,
    )
    vault_tls_verify = serializers.BooleanField(
        help_text=_("Whether to verify the Vault server certificate"),
        required=False,
    )

    keycloak_url = serializers.CharField(
        help_text=_("URL of the Keycloak server"),
        required=False,
    )

    keycloak_realm = serializers.CharField(
        help_text=_("Keycloak realm for Rancher"),
        required=False,
    )

    keycloak_user_realm = serializers.CharField(
        help_text=_("Keycloak user realm for auth"),
        required=False,
    )

    keycloak_username = serializers.CharField(
        help_text=_("Username of the Keycloak integration user"),
        required=False,
    )

    keycloak_password = serializers.CharField(
        help_text=_("Password of the Keycloak integration user"),
        required=False,
    )

    keycloak_sync_frequency = serializers.IntegerField(
        help_text=_("Frequency in minutes for syncing Keycloak users"),
        required=False,
    )

    keycloak_ssl_verify = serializers.BooleanField(
        help_text=_("Indicates whether verify SSL certificates"),
        required=False,
    )

    argocd_k8s_namespace = serializers.CharField(
        help_text=_("Namespace where ArgoCD is deployed"),
        required=False,
    )

    argocd_k8s_kubeconfig = serializers.CharField(
        help_text=_("Kubeconfig with access to namespace where ArgoCD is deployed"),
        required=False,
    )

    base_image_name = serializers.CharField(
        help_text=_("Base image name"),
        required=False,
    )

    private_registry_url = serializers.CharField(
        help_text=_("URL of a private registry for a cluster"),
        required=False,
    )

    private_registry_user = serializers.CharField(
        help_text=_("Username for accessing a private registry"),
        required=False,
    )

    private_registry_password = serializers.CharField(
        help_text=_("Password for accessing a private registry"),
        required=False,
    )

    k8s_version = serializers.CharField(
        help_text=_("Kubernetes version"),
        required=False,
    )

    node_disk_driver = serializers.ChoiceField(
        required=False,
        help_text=_("OpenStack disk driver for Rancher nodes"),
        choices=["sd", "vd"],
    )


class OrderNotificationSecretOptionsSerializer(serializers.Serializer):
    """Who gets told about a new order.

    Declared as secret options rather than plugin options: plugin_options is
    rendered to every marketplace consumer (public offering endpoint, order and
    resource serializers), and provider-internal mailboxes are contact details,
    not catalogue data. secret_options is gated by can_see_secret_options, so
    only the provider organization sees these.
    """

    order_notification_emails = serializers.ListField(
        child=serializers.EmailField(),
        required=False,
        allow_empty=True,
        max_length=MAX_ORDER_NOTIFICATION_EMAILS,
        help_text="Email addresses notified about every new order for this "
        "offering, once the consumer side has approved it, or when it is placed "
        "if it needs no consumer approval. Provider approval is not awaited. "
        "Intended for "
        "provider-side mailboxes which do not belong to a Waldur user, so these "
        "addresses are notified even if a user with the same address disabled "
        f"notifications. At most {MAX_ORDER_NOTIFICATION_EMAILS} addresses.",
    )
    order_notification_roles = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True,
        max_length=MAX_ORDER_NOTIFICATION_ROLES,
        help_text="List of organization or offering role names (e.g. "
        "'CUSTOMER.OWNER', 'OFFERING.MANAGER') whose holders are notified about "
        "every new order for this offering, once the consumer side has approved "
        "it, or when it is placed if it needs no consumer approval. Provider "
        "approval is not awaited. Names are resolved on the provider organization and on "
        "the offering itself. Users who disabled notifications in their profile "
        f"are skipped. At most {MAX_ORDER_NOTIFICATION_ROLES} names.",
    )

    def validate_order_notification_roles(self, value):
        return validate_provider_role_names(value)


class GenericSecretOptionsSerializer(serializers.Serializer):
    pass


class MergedSecretOptionsSerializer(
    OrderNotificationSecretOptionsSerializer,
    HeappeSecretOptionsSerializer,
    OpenstackSecretOptionsSerializer,
    GLAuthSecretOptionsSerializer,
    SupportSecretOptionsSerializer,
    ScriptSecretOptionsSerializer,
    GenericSecretOptionsSerializer,
    RemoteServiceSecretOptionsSerializer,
    RancherSecretOptionsSerializer,
):
    pass


@extend_schema_field(MergedPluginOptionsSerializer)
class MergedPluginOptionsField(serializers.JSONField):
    pass


@extend_schema_field(MergedSecretOptionsSerializer)
class MergedSecretOptionsField(serializers.JSONField):
    pass


class ReportSectionSerializer(serializers.Serializer):
    header = serializers.CharField(help_text="Section header text")
    body = serializers.CharField(help_text="Section body content")


class ResourceReportSerializer(serializers.Serializer):
    report = ReportSectionSerializer(many=True)

    def validate_report(self, report):
        if len(report) == 0:
            raise serializers.ValidationError(
                "Report object should contain at least one section."
            )

        return report


@extend_schema_field(serializers.ListField(child=ReportSectionSerializer()))
class ResourceReportField(serializers.JSONField):
    pass


class ServiceProviderSerializer(
    core_serializers.RestrictedSerializerMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    def validate_account_options(self, value):
        """Refuse provider scope while any user's usernames still disagree.

        Turning the scope on is what makes offering accounts read through a single
        provider account, so it cannot be done while it is ambiguous which username
        that account should carry. The conflicts are reported by the provider's
        ``username_conflicts`` action and resolved by ``adopt_provider_accounts``.
        """
        if (
            value.get("account_scope") == AccountScopes.PROVIDER
            and self.instance is not None
            and self.instance.account_scope != AccountScopes.PROVIDER
        ):
            conflicts = accounts_utils.provider_username_conflicts(self.instance)
            if conflicts:
                raise serializers.ValidationError(
                    _(
                        "%(count)d user(s) hold different usernames on different "
                        "offerings of this provider. Resolve them with the "
                        "adopt_provider_accounts action before enabling "
                        "provider-level accounts."
                    )
                    % {"count": len(conflicts)}
                )
        return value

    def update(self, instance, validated_data):
        """Adopt the provider's existing accounts when the scope is turned on.

        Validation only refuses an ambiguous flip; nothing used to act on a
        clean one, so an operator could enable provider scope and have every
        existing account stay per-offering while only new ones were backed --
        the mixed state the setting exists to remove. validate_account_scope
        has already established there are no unresolved conflicts, so the
        adoption cannot pick a username arbitrarily.
        """
        was_provider_scope = instance.account_scope == AccountScopes.PROVIDER
        changes = validated_data.pop("account_options", None)
        instance = super().update(instance, validated_data)
        if changes is not None:
            instance.account_options = merge_account_options(
                instance.account_options, changes
            )
            instance.save(update_fields=["account_options"])
        if not was_provider_scope and instance.account_scope == AccountScopes.PROVIDER:
            adopted = accounts_utils.adopt_provider_accounts(instance)
            logger.info("Provider scope enabled for %s; adopted %s", instance, adopted)
        return instance

    class Meta:
        model = models.ServiceProvider
        fields = (
            "url",
            "uuid",
            "created",
            "description",
            "enable_notifications",
            "show_supplier_details",
            "customer",
            "customer_name",
            "customer_uuid",
            "customer_image",
            "customer_abbreviation",
            "customer_slug",
            "customer_native_name",
            "customer_country",
            "image",
            "organization_groups",
            "description",
            "offering_count",
            "allowed_domains",
            "account_options",
        )
        related_paths = {
            "customer": ("uuid", "name", "native_name", "abbreviation", "slug")
        }
        protected_fields = ("customer",)
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-service-provider-detail",
            },
            "customer": {"lookup_field": "uuid"},
        }

    customer_image = serializers.ImageField(source="customer.image", read_only=True)
    customer_country = serializers.CharField(source="customer.country", read_only=True)
    organization_groups = structure_serializers.OrganizationGroupSerializer(
        many=True, read_only=True
    )
    account_options = ProviderAccountOptionsSerializer(
        required=False,
        help_text=(
            "Account settings for this provider's offerings, under the same keys "
            "as an offering's plugin options. Each applies to every offering that "
            "does not set its own; project_groups_enabled is the provider's own. "
            "Updated key by key: an omitted key is kept, and a blank value "
            "removes it."
        ),
    )

    def create(self, validated_data):
        options = validated_data.pop("account_options", None)
        instance = super().create(validated_data)
        if options:
            instance.account_options = merge_account_options({}, options)
            instance.save(update_fields=["account_options"])
        return instance

    # Declared explicitly so the schema renders an array; a bare JSONField is
    # mapped to a free-form object by JSONFieldExtension.
    allowed_domains = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_(
            "List of allowed domains for offering endpoints. "
            "Only staff can modify this field. "
        ),
    )

    def get_fields(self):
        fields = super().get_fields()

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        request = self.context["request"]
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        if request.user.is_anonymous:
            fields.pop("enable_notifications", None)

        if not has_staff_access(request):
            if "allowed_domains" in fields:
                fields["allowed_domains"].read_only = True

        return fields

    _validate_domain = DomainNameValidator()

    def validate_allowed_domains(self, value) -> list:
        if not isinstance(value, list):
            raise serializers.ValidationError(
                _("allowed_domains must be a list of domain names.")
            )
        for domain in value:
            if not isinstance(domain, str) or not domain.strip():
                raise serializers.ValidationError(
                    _("Error, domain entry must be a non-empty string.")
                )
            try:
                self._validate_domain(domain)
            except ValidationError:
                raise serializers.ValidationError(
                    _(
                        "'%(domain)s' is not a valid domain name. Please provide domains in format e.g. 'example.com' or 'api.provider.org'"
                    )
                    % {"domain": domain}
                )
        return value

    def validate(self, attrs):
        if not self.instance:
            permissions.can_register_service_provider(
                self.context["request"], attrs["customer"]
            )
        return attrs


class ServiceProviderApiSecretCodeSerializer(serializers.Serializer):
    api_secret_code = serializers.CharField(
        read_only=True,
        help_text="API secret code for authenticating service provider requests",
    )


class ServiceProviderComplianceOverviewSerializer(serializers.Serializer):
    """Serializer for service provider compliance statistics overview."""

    offering_uuid = serializers.UUIDField(read_only=True)
    offering_name = serializers.CharField(read_only=True)
    checklist_name = serializers.CharField(read_only=True, allow_null=True)
    total_users = serializers.IntegerField(read_only=True)
    users_with_completions = serializers.IntegerField(read_only=True)
    completed_users = serializers.IntegerField(read_only=True)
    pending_users = serializers.IntegerField(read_only=True)
    compliance_rate = serializers.FloatField(read_only=True)


class ServiceProviderChecklistSummarySerializer(serializers.Serializer):
    """Serializer for service provider checklist summary data."""

    checklist_uuid = serializers.UUIDField(read_only=True)
    checklist_name = serializers.CharField(read_only=True)
    questions_count = serializers.IntegerField(read_only=True)
    offerings_count = serializers.IntegerField(read_only=True)


class ServiceProviderOfferingUserComplianceSerializer(serializers.ModelSerializer):
    """Serializer for offering users with compliance status for service providers."""

    user_full_name = serializers.CharField(source="user.get_full_name", read_only=True)
    user_email = serializers.CharField(source="user.email", read_only=True)
    offering_name = serializers.CharField(source="offering.name", read_only=True)
    checklist_name = serializers.CharField(
        source="offering.compliance_checklist.name", read_only=True, allow_null=True
    )
    completion_percentage = serializers.SerializerMethodField()
    compliance_status = serializers.SerializerMethodField()
    last_updated = serializers.SerializerMethodField()

    class Meta:
        model = models.OfferingUser
        fields = (
            "uuid",
            "user_full_name",
            "user_email",
            "offering_name",
            "checklist_name",
            "username",
            "state",
            "completion_percentage",
            "compliance_status",
            "last_updated",
            "created",
        )
        read_only_fields = fields

    def _get_checklist_completion(self, obj):
        """
        Helper method to retrieve ChecklistCompletion for an OfferingUser.

        Returns:
            tuple: (checklist, completion) where:
                - checklist: The compliance checklist or None if not available
                - completion: ChecklistCompletion instance or None if not found
        """
        checklist = obj.offering.compliance_checklist
        if not checklist:
            return checklist, None

        try:
            content_type = ContentType.objects.get_for_model(obj)
            completion = checklist_models.ChecklistCompletion.objects.get(
                scope_content_type=content_type,
                scope_object_id=obj.id,
                checklist=checklist,
            )
            return checklist, completion
        except checklist_models.ChecklistCompletion.DoesNotExist:
            return checklist, None

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_completion_percentage(self, obj):
        """Get completion percentage for the offering user's checklist."""
        checklist, completion = self._get_checklist_completion(obj)

        if not checklist:
            return None
        if not completion:
            return 0

        return completion.get_completion_percentage()

    @extend_schema_field(serializers.CharField())
    def get_compliance_status(self, obj):
        """Get compliance status: completed, pending, or no_checklist."""
        checklist, completion = self._get_checklist_completion(obj)

        if not checklist:
            return "no_checklist"
        if not completion:
            return "pending"

        return "completed" if completion.is_completed else "pending"

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_last_updated(self, obj):
        """Get the last time the completion was updated."""
        checklist, completion = self._get_checklist_completion(obj)

        if not checklist or not completion:
            return None

        return completion.modified


class SetOfferingsUsernameSerializer(serializers.Serializer):
    user_uuid = serializers.UUIDField(help_text="UUID of the user")
    username = serializers.CharField(
        allow_blank=True, help_text="Username for offering access"
    )


OPTION_ATTRIBUTE_TYPES = ("choice", "list")


def is_default_option(default, key) -> bool:
    """A list attribute's default is a list of option keys, a choice's is one key."""
    if isinstance(default, list):
        return key in default
    return default == key


def make_unique_key(model, base: str, fallback: str, taken=(), **scope) -> str:
    """Build a key that is free in ``model`` within ``scope``.

    Section and attribute keys are primary keys shared by every category, so a
    key derived from a title alone collides as soon as two categories use the
    same section name; numbering the candidate keeps it readable.
    """
    base = slugify(base).replace("-", "_")[:240] or fallback
    key = base
    suffix = 2
    while key in taken or model.objects.filter(key=key, **scope).exists():
        key = f"{base}_{suffix}"
        suffix += 1
    return key


def reject_key_change(serializer, attrs):
    """Keys are referenced by offerings and options; renaming one orphans them.

    For sections and attributes the key is also the primary key, so a changed
    key would make Django insert a second row instead of renaming the first.
    """
    instance = serializer.instance
    if instance is not None and "key" in attrs and attrs["key"] != instance.key:
        raise serializers.ValidationError(
            {"key": _("Key cannot be changed once it is created.")}
        )


GENERATED_KEY_ATTEMPTS = 5


def create_with_generated_key(create, validated_data, make_key):
    """Create a row whose key was not given, retrying on a key collision.

    The free key is looked up before the insert, so two requests generating
    the same key at once would otherwise end in an IntegrityError.
    """
    taken = set()
    for attempt in range(GENERATED_KEY_ATTEMPTS):
        validated_data["key"] = make_key(taken)
        try:
            with transaction.atomic():
                return create(validated_data)
        except IntegrityError:
            if attempt == GENERATED_KEY_ATTEMPTS - 1:
                raise
            taken.add(validated_data["key"])


class NestedAttributeOptionSerializer(serializers.ModelSerializer):
    is_default = serializers.SerializerMethodField()

    class Meta:
        model = models.AttributeOption
        fields = ("uuid", "key", "title", "is_default")

    def get_is_default(self, obj) -> bool:
        """Return True if this option is the default for its attribute."""
        return is_default_option(obj.attribute.default, obj.key)


class NestedAttributeSerializer(serializers.ModelSerializer):
    options = NestedAttributeOptionSerializer(many=True)

    class Meta:
        model = models.Attribute
        fields = ("uuid", "key", "title", "type", "options", "required", "default")


class NestedSectionSerializer(serializers.ModelSerializer):
    attributes = NestedAttributeSerializer(many=True, read_only=True)

    class Meta:
        model = models.Section
        fields = ("key", "title", "attributes", "is_standalone")


class NestedColumnSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.CategoryColumn
        fields = ("uuid", "index", "title", "attribute", "widget")


class CategoryColumnSerializer(NestedColumnSerializer):
    category = serializers.HyperlinkedRelatedField(
        queryset=models.Category.objects.all(),
        view_name="marketplace-category-detail",
        lookup_field="uuid",
    )

    class Meta(NestedColumnSerializer.Meta):
        fields = NestedColumnSerializer.Meta.fields + ("category",)


class CategoryComponentSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.CategoryComponent
        fields = ("type", "name", "description", "measured_unit")


class CategoryHelpArticleSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.CategoryHelpArticle
        fields = ("title", "url")


class CategorySerializerForForNestedFields(
    serializers.HyperlinkedModelSerializer,
):
    class Meta:
        model = models.Category
        fields = ("url", "uuid", "title")
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "marketplace-category-detail"}
        }


class CategoryHelpArticlesSerializer(serializers.ModelSerializer):
    categories = CategorySerializerForForNestedFields(many=True)

    class Meta:
        model = models.CategoryHelpArticle
        fields = ("title", "url", "categories")

    def create(self, validated_data):
        categories = validated_data.pop("categories")
        article = models.CategoryHelpArticle.objects.create(**validated_data)
        for category in categories:
            category = models.Category.objects.get(**category)
            article.categories.add(category)
        return article

    def update(self, instance, validated_data):
        categories = validated_data.pop("categories")
        article = super().update(instance, validated_data)
        instance.categories.clear()
        for category in categories:
            category = models.Category.objects.get(**category)
            instance.categories.add(category)
        return article


class CategoryComponentsSerializer(serializers.ModelSerializer):
    category = CategorySerializerForForNestedFields()

    class Meta:
        model = models.CategoryComponent
        fields = ("uuid", "type", "name", "description", "measured_unit", "category")

    def create(self, validated_data):
        category = validated_data.pop("category")
        category = models.Category.objects.get(**category)
        validated_data["category"] = category
        return super().create(validated_data)

    def update(self, instance, validated_data):
        category = validated_data.pop("category")
        category = models.Category.objects.get(**category)
        validated_data["category"] = category
        return super().update(instance, validated_data)


class CategoryGroupSerializer(
    core_serializers.AugmentedSerializerMixin,
    core_serializers.RestrictedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    class Meta:
        model = models.CategoryGroup
        fields = (
            "url",
            "uuid",
            "title",
            "description",
            "icon",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-category-group-detail",
            },
        }


# Who OfferingGroupSerializer.validate lets create a group. Change the two
# together.
OFFERING_GROUP_CREATE_ACCESS = access.custom(
    f"Staff, or who holds {PermissionEnum.CREATE_OFFERING.value} on the "
    "organization named in the request or on its service provider."
)


class OfferingGroupSerializer(
    core_serializers.AugmentedSerializerMixin,
    core_serializers.RestrictedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    class Meta:
        model = models.OfferingGroup
        fields = (
            "url",
            "uuid",
            "created",
            "title",
            "description",
            "icon",
            "customer",
            "customer_uuid",
            "customer_name",
        )
        related_paths = {"customer": ("uuid", "name")}
        protected_fields = ("customer",)
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-offering-group-detail",
            },
            "customer": {
                "lookup_field": "uuid",
                "view_name": "customer-detail",
            },
        }

    def validate(self, attrs):
        if not self.instance:
            customer = attrs.get("customer")
            if not models.ServiceProvider.objects.filter(customer=customer).exists():
                raise serializers.ValidationError(
                    {"customer": _("Customer should be a service provider.")}
                )
            # A role on the organization's ServiceProvider counts as well, as it
            # does for updating and deleting a group.
            if not has_permission_on_any_source(
                self.context["request"],
                PermissionEnum.CREATE_OFFERING,
                customer,
                ["*", "serviceprovider"],
            ):
                raise PermissionDenied()
        return attrs


class OfferingGroupAssignSerializer(serializers.Serializer):
    """Body of the ``set_offering_group`` action.

    Pass ``offering_group: <uuid>`` to assign or ``offering_group: null`` to
    clear. Validation that the group's customer matches the offering's
    customer is performed in the action handler.
    """

    offering_group = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.OfferingGroup.objects.all(),
        allow_null=True,
        required=True,
        help_text="OfferingGroup UUID. Pass null to remove the assignment.",
    )


# Who PosixIdPoolSerializer.validate lets create a pool: the permission held on
# the organization of the service provider or offering the request names.
# Change the two together.
CREATES_POSIX_ID_POOL = access.permission(
    PermissionEnum.MANAGE_POSIX_ID_POOL,
    ["service_provider.customer", "offering.customer"],
)


class TagSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    offering_count = serializers.SerializerMethodField()
    created_by_username = serializers.ReadOnlyField(source="created_by.username")
    created_by_full_name = serializers.ReadOnlyField(source="created_by.full_name")

    class Meta:
        model = models.Tag
        fields = (
            "url",
            "uuid",
            "name",
            "description",
            "offering_count",
            "created",
            "created_by_username",
            "created_by_full_name",
        )
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "marketplace-tag-detail"},
        }

    def get_offering_count(self, tag) -> int:
        """
        Return offering count filtered by user permissions.
        Staff sees all offerings.
        Service providers see their own + active/paused/archived public offerings.
        """

        request = self.context.get("request")
        if not request:
            return 0

        user = request.user
        offerings = tag.offerings.all()

        # Staff and support see all
        if not user.is_anonymous and (user.is_staff or user.is_support):
            return offerings.count()

        if user.is_anonymous:
            return offerings.filter(state=models.Offering.States.ACTIVE).count()

        # Get connected customers for this user that have service providers
        connected_customers = get_connected_customers(user)
        user_customers = structure_models.Customer.objects.filter(
            id__in=connected_customers,
            serviceprovider__isnull=False,
        )

        # Filter: own offerings (any state) OR public visible states
        visible_states = [
            models.Offering.States.ACTIVE,
            models.Offering.States.PAUSED,
            models.Offering.States.ARCHIVED,
        ]

        return (
            offerings.filter(
                Q(customer__in=user_customers)  # Own offerings
                | Q(state__in=visible_states)  # Public visible offerings
            )
            .distinct()
            .count()
        )

    def create(self, validated_data):
        # Set created_by from request
        request = self.context.get("request")
        if request and request.user.is_authenticated:
            validated_data["created_by"] = request.user
        return super().create(validated_data)


class NestedTagSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Tag
        fields = ("uuid", "name")


class MarketplaceCategorySerializer(
    core_serializers.AugmentedSerializerMixin,
    core_serializers.RestrictedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    offering_count = serializers.SerializerMethodField()
    available_offerings_count = serializers.IntegerField(read_only=True)
    sections = NestedSectionSerializer(many=True, read_only=True)
    columns = NestedColumnSerializer(many=True, read_only=True)
    components = CategoryComponentSerializer(many=True, read_only=True)
    articles = CategoryHelpArticleSerializer(many=True, read_only=True)

    @staticmethod
    def eager_load(queryset, request):
        return queryset.distinct().prefetch_related(
            Prefetch(
                "sections",
                queryset=models.Section.objects.order_by("created", "key"),
            ),
            Prefetch(
                "sections__attributes",
                queryset=models.Attribute.objects.order_by("created", "key"),
            ),
            Prefetch(
                "sections__attributes__options",
                queryset=models.AttributeOption.objects.order_by("id"),
            ),
        )

    def get_offering_count(self, category) -> int:
        request = self.context["request"]
        customer_uuid = request.GET.get("customer_uuid")
        shared = request.GET.get("shared")

        try:
            shared = forms.NullBooleanField().to_python(shared)
        except rf_exceptions.ValidationError:
            shared = None

        try:
            accessible = forms.NullBooleanField().to_python(
                request.GET.get("accessible")
            )
        except rf_exceptions.ValidationError:
            accessible = None

        # counting available offerings for resource order.
        offerings = (
            models.Offering.objects.filter(category=category)
            .filter_by_ordering_availability_for_user(request.user)
            .order_by()
        )

        # When accessible=true, exclude restricted offerings the user cannot
        # order (even consumed ones), matching the `accessible` offerings filter
        # so quick-add category counts do not include non-orderable offerings.
        if accessible:
            offerings = offerings.filter_accessible_for_user(request.user)

        allowed_customer_uuid = request.query_params.get("allowed_customer_uuid")
        if allowed_customer_uuid and core_utils.is_uuid_like(allowed_customer_uuid):
            offerings = offerings.filter_for_customer(allowed_customer_uuid)

        project_uuid = request.query_params.get("project_uuid")
        if project_uuid and core_utils.is_uuid_like(project_uuid):
            offerings = offerings.filter_for_project(project_uuid)

        offering_name = request.query_params.get("offering_name")
        if offering_name:
            offerings = offerings.filter(name__icontains=offering_name)

        if customer_uuid:
            offerings = offerings.filter(customer__uuid=customer_uuid)

        if shared is not None:
            offerings = offerings.filter(shared=shared)

        return offerings.count()

    class Meta:
        model = models.Category
        fields = (
            "url",
            "uuid",
            "title",
            "description",
            "icon",
            "default_vm_category",
            "default_volume_category",
            "offering_count",
            "available_offerings_count",
            "sections",
            "columns",
            "components",
            "articles",
            "group",
        )
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "marketplace-category-detail"},
            "group": {
                "lookup_field": "uuid",
                "view_name": "marketplace-category-group-detail",
            },
        }

    def validate(self, data):
        data = super().validate(data)

        for flag in [
            "default_volume_category",
            "default_vm_category",
        ]:
            if data.get(flag):
                category_exists = (
                    models.Category.objects.filter(**{flag: True})
                    .exclude(id=self.instance.id if self.instance else None)
                    .exists()
                )
                if category_exists:
                    raise serializers.ValidationError(
                        {
                            flag: _("A category with {} as {} already exists.").format(
                                flag.replace("_", " "), data[flag]
                            ),
                        }
                    )

        return data


PriceSerializer = serializers.DecimalField(
    min_value=Decimal(0),
    max_digits=common_mixins.PRICE_MAX_DIGITS,
    decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
)


def validate_components(
    new_keys: set[str], valid_keys: set[str], plan: models.Plan
) -> dict[str, models.PlanComponent]:
    invalid_components = ", ".join(sorted(new_keys - valid_keys))
    if invalid_components:
        raise serializers.ValidationError(
            _("Invalid components %s.") % invalid_components
        )

    old_keys = set(plan.components.values_list("component__type", flat=True))
    for key in new_keys - old_keys:
        component = plan.offering.components.get(type=key)
        models.PlanComponent.objects.create(plan=plan, component=component)

    return {component.component.type: component for component in plan.components.all()}


class PricesUpdateSerializer(serializers.Serializer):
    prices = serializers.DictField(child=PriceSerializer)

    def save(self):
        plan: models.Plan = self.instance
        future_prices = self.validated_data["prices"]
        new_keys = set(future_prices.keys())
        valid_types = {component.type for component in plan.offering.components.all()}
        component_map = validate_components(new_keys, valid_types, plan)
        if models.Resource.objects.filter(plan=plan).exists():
            price_field = "future_price"
        else:
            price_field = "price"
        for key, old_component in component_map.items():
            new_price = future_prices.get(key, 0)
            old_price = getattr(old_component, price_field)
            if old_price is None:
                # A missing future price means the current price carries over,
                # so that is the value the new one has to be compared against.
                old_price = old_component.price
            if not prices_are_equal(old_price, new_price):
                setattr(old_component, price_field, new_price)
                old_component.save(update_fields=[price_field])


class QuotasUpdateSerializer(serializers.Serializer):
    quotas = serializers.DictField(
        child=serializers.IntegerField(min_value=0),
        help_text="Dictionary of quotas to update",
    )

    def save(self):
        new_quotas = self.validated_data["quotas"]
        new_keys = set(new_quotas.keys())
        plan: models.Plan = self.instance

        # Every billing type whose charge is the plan's amount times its price:
        # a fixed component billed per period, a setup fee, a plan-switch fee.
        # A prepaid one-time component is excluded because its quantity comes
        # from the limit the customer requests and the length of the
        # subscription, so an amount here would be settable and then ignored.
        #
        # Restricted to FIXED alone, this endpoint rejected the whole request
        # whenever the form offered a one-time component beside a fixed one —
        # which is every offering that charges a setup fee — so no amount could
        # be saved at all and every one of them sat at the field's default.
        resolved = billing_mode.resolve_plan(plan)
        valid_types = {
            effective.type
            for effective in resolved.components.values()
            if effective.billing_type
            in (
                BillingTypes.FIXED,
                BillingTypes.ONE_TIME,
                BillingTypes.ON_PLAN_SWITCH,
            )
            and not effective.is_prepaid
        }
        component_map = validate_components(new_keys, valid_types, plan)
        for key, old_component in component_map.items():
            if key not in new_quotas:
                # Only what the caller named. Defaulting the rest to zero would
                # wipe the amount of any component the form did not show.
                continue
            new_amount = new_quotas[key]
            if old_component.amount != new_amount:
                old_component.amount = new_amount
                old_component.save(update_fields=["amount"])


class DiscountConfigSerializer(serializers.Serializer):
    """Serializer for individual component discount configuration."""

    discount_formula = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        help_text=(
            "Volume discount formula evaluated with the billed quantity bound "
            "to `usage`; returns a discount percentage (0-100). Empty removes "
            "the discount. Example: '10 if usage >= 100 else 0'."
        ),
    )
    discount_aggregation = serializers.ChoiceField(
        choices=DiscountAggregations.CHOICES,
        required=False,
        help_text=(
            "Whether the discount is computed on a single resource's usage or "
            "aggregated across all of the customer's resources of the offering."
        ),
    )

    def validate_discount_formula(self, value):
        value = (value or "").strip()
        if value:
            try:
                common_formula.validate(value, ("usage",))
            except common_formula.FormulaError as error:
                raise serializers.ValidationError(str(error))
        return value


class DiscountsUpdateSerializer(serializers.Serializer):
    """Serializer for updating discounts for multiple plan components."""

    discounts = serializers.DictField(
        child=DiscountConfigSerializer(),
        help_text="Dictionary mapping component types to their discount configuration.",
    )

    def validate_discounts(self, value):
        """Validate that component types exist in the plan's offering."""
        plan: models.Plan = self.instance

        new_keys = set(value.keys())
        valid_types = {component.type for component in plan.offering.components.all()}

        invalid_types = new_keys - valid_types
        if invalid_types:
            raise serializers.ValidationError(
                f"Invalid component types: {', '.join(invalid_types)}. "
                f"Valid types are: {', '.join(valid_types)}"
            )

        return value

    def save(self):
        """Apply discount configuration to plan components."""
        plan: models.Plan = self.instance
        discounts_config = self.validated_data["discounts"]

        updated_components = []

        for component_type, discount_data in discounts_config.items():
            try:
                plan_component = plan.components.get(component__type=component_type)
            except models.PlanComponent.DoesNotExist:
                logger.warning(
                    f"PlanComponent with type '{component_type}' not found in plan '{plan.uuid}'. "
                    "Skipping discount update for this component."
                )
                continue

            # Empty formula clears the discount.
            new_formula = (discount_data.get("discount_formula") or "").strip()
            new_aggregation = discount_data.get(
                "discount_aggregation", plan_component.discount_aggregation
            )

            changed_fields = []
            if plan_component.discount_formula != new_formula:
                plan_component.discount_formula = new_formula
                changed_fields.append("discount_formula")
            if plan_component.discount_aggregation != new_aggregation:
                plan_component.discount_aggregation = new_aggregation
                changed_fields.append("discount_aggregation")

            if changed_fields:
                plan_component.save(update_fields=changed_fields)
                updated_components.append(
                    {
                        "component_type": component_type,
                        "discount_formula": new_formula,
                        "discount_aggregation": new_aggregation,
                    }
                )

                logger.info(
                    f"Updated discount for plan component '{component_type}' in plan '{plan.uuid}'. "
                    f"Formula: {new_formula!r}, scope: {new_aggregation!r}"
                )

        return updated_components


class NestedPlanComponentSerializer(serializers.ModelSerializer):
    """Plan component with the billing fields resolved for its plan.

    ``billing_type``, ``measured_unit``, ``is_prepaid`` and ``limit_period``
    come from the plan's billing mode for builtin components and from the
    offering component otherwise.
    """

    type = serializers.ReadOnlyField(source="component.type")
    name = serializers.ReadOnlyField(source="component.name")
    measured_unit = serializers.SerializerMethodField()
    billing_type = serializers.SerializerMethodField()
    is_prepaid = serializers.SerializerMethodField()
    limit_period = serializers.SerializerMethodField()
    discount_description = serializers.SerializerMethodField()

    class Meta:
        model = models.PlanComponent
        fields = (
            "type",
            "name",
            "measured_unit",
            "billing_type",
            "is_prepaid",
            "limit_period",
            "amount",
            "price",
            "future_price",
            "discount_formula",
            "discount_aggregation",
            "discount_description",
        )

    @staticmethod
    def _effective(plan_component):
        if plan_component.component is None:
            return None
        return billing_mode.resolve_component(
            plan_component.component, plan_component.plan
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_measured_unit(self, plan_component):
        effective = self._effective(plan_component)
        return effective.measured_unit if effective else None

    @extend_schema_field(serializers.ChoiceField(choices=BillingTypes.CHOICES))
    def get_billing_type(self, plan_component):
        effective = self._effective(plan_component)
        return effective.billing_type if effective else None

    @extend_schema_field(serializers.BooleanField())
    def get_is_prepaid(self, plan_component):
        effective = self._effective(plan_component)
        return effective.is_prepaid if effective else False

    @extend_schema_field(serializers.ChoiceField(choices=LimitPeriods.CHOICES))
    def get_limit_period(self, plan_component):
        effective = self._effective(plan_component)
        return effective.limit_period if effective else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_discount_description(self, component):
        if not component.discount_formula.strip():
            return None
        return f"Volume discount (% of usage): {component.discount_formula}"


class BasePlanSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    organization_groups = structure_serializers.OrganizationGroupSerializer(
        many=True, read_only=True
    )
    is_active = serializers.SerializerMethodField()
    description = core_serializers.HTMLCleanField(
        required=False, allow_blank=True, max_length=DESCRIPTION_LENGTH
    )
    components = NestedPlanComponentSerializer(many=True, read_only=True)
    # The model properties sum Decimal prices, so a priced plan gave a Decimal, which
    # rendered as a string, and a free plan the int 0, which rendered as a number. The
    # schema declares a number, so render one.
    init_price = serializers.FloatField(read_only=True)
    switch_price = serializers.FloatField(read_only=True)
    billing_mode = serializers.ChoiceField(
        choices=BillingModes.CHOICES,
        required=False,
        default=BillingModes.INHERIT,
        help_text=_(
            "How the offering's builtin components are billed under this plan. "
            "Custom components keep their own accounting type."
        ),
    )

    class Meta:
        model = models.Plan
        fields = (
            "url",
            "uuid",
            "name",
            "description",
            "article_code",
            "max_amount",
            "archived",
            "billing_mode",
            "is_active",
            "unit_price",
            "unit",
            "init_price",
            "switch_price",
            "backend_id",
            "organization_groups",
            "components",
        )
        # A plan is archived through the archive action, which takes
        # ARCHIVE_OFFERING_PLAN, not created archived. unit_price stays
        # writable: a new plan takes the one the plan form sends.
        read_only_fields = ("archived",)
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
        }

    def get_fields(self):
        fields = super().get_fields()
        method = self.context["view"].request.method
        fields["prices"] = serializers.SerializerMethodField()
        fields["future_prices"] = serializers.SerializerMethodField()
        fields["quotas"] = serializers.SerializerMethodField()
        fields["resources_count"] = serializers.SerializerMethodField()
        if method == "GET":
            fields["plan_type"] = serializers.SerializerMethodField()
            fields["minimal_price"] = serializers.SerializerMethodField()
        return fields

    def get_is_active(self, plan: models.Plan) -> bool:
        return plan.is_active

    def get_prices(self, plan: models.Plan) -> dict[str, str]:
        return {item.component.type: item.price for item in plan.components.all()}

    def get_future_prices(self, plan: models.Plan) -> dict[str, str]:
        return {
            item.component.type: item.future_price for item in plan.components.all()
        }

    def get_quotas(self, plan: models.Plan) -> dict[str, int]:
        return {item.component.type: item.amount for item in plan.components.all()}

    def get_resources_count(self, plan: models.Plan) -> int:
        # Annotated by utils.get_plans_available_for_user. This serializer is
        # also used on querysets that carry no annotation, hence the fallback.
        annotated = getattr(plan, "resources_count", None)
        if annotated is not None:
            return annotated
        return models.Resource.objects.filter(plan=plan).count()

    def get_plan_type(self, plan: models.Plan) -> str:
        plan_type = None
        components_types = set()

        for plan_component in plan.components.all():
            offering_component = plan_component.component
            if offering_component is None:
                continue

            if plan_component.price:
                components_types.add(
                    billing_mode.resolve_component(
                        offering_component, plan
                    ).billing_type
                )

        if len(components_types) == 1:
            if BillingTypes.USAGE in components_types:
                plan_type = "usage-based"
            if BillingTypes.FIXED in components_types:
                plan_type = "fixed"
            if BillingTypes.ONE_TIME in components_types:
                plan_type = "one-time"
            if BillingTypes.ON_PLAN_SWITCH in components_types:
                plan_type = "on-plan-switch"
            if BillingTypes.LIMIT in components_types:
                plan_type = "limit"
        elif len(components_types) > 1:
            plan_type = "mixed"

        return plan_type

    def get_minimal_price(self, plan: models.Plan) -> str:
        price = Decimal(0)

        components: QuerySet[models.PlanComponent] = plan.components.all()

        for plan_component in components:
            offering_component = plan_component.component
            if offering_component is None:
                continue

            if plan_component.price:
                effective = billing_mode.resolve_component(offering_component, plan)
                if effective.billing_type == BillingTypes.LIMIT:
                    price += plan_component.price
                elif effective.billing_type in (
                    BillingTypes.FIXED,
                    BillingTypes.ONE_TIME,
                ):
                    # Both are the plan's amount times its price. One-time used
                    # the bare price, which read as the fee for a single unit
                    # however many the plan sold.
                    price += plan_component.price * (plan_component.amount or 1)

        # Always a decimal string, as the schema declares. Returning the sum as is
        # gave the int 0 for a plan without priced components, which rendered as a
        # JSON number and broke clients generated from the schema. The precision
        # allows any sum of prices times amounts: the default 28 digits would raise
        # InvalidOperation from 1e18 up. Fixed-point format, because str() renders a
        # zero Decimal as "0E-10".
        with localcontext() as context:
            context.prec = 60
            return f"{price.quantize(PRICE_QUANTUM):f}"


class BasePublicPlanSerializer(BasePlanSerializer):
    """Serializer to display the public plan without offering info."""

    url = PublicPlanField(
        lookup_field="uuid",
        lookup_url_kwarg="plan_uuid",
        view_name="marketplace-public-offering-plan-detail",
        queryset=models.Plan.objects.all(),
    )


class BaseProviderPlanSerializer(BasePlanSerializer):
    """Serializer to display the provider's plan without offering info."""

    class Meta(BasePlanSerializer.Meta):
        view_name = "marketplace-plan-detail"


# Who ProviderPlanDetailsSerializer.validate lets create a plan. Change the two
# together.
PLAN_CREATE_ACCESS = access.custom(
    f"Staff, or who holds {PermissionEnum.CREATE_OFFERING_PLAN.value} on the "
    "organization of the offering named in the request."
)


class ProviderPlanDetailsSerializer(BaseProviderPlanSerializer):
    """Serializer to display the provider's plan in the REST API."""

    class Meta(BaseProviderPlanSerializer.Meta):
        fields = BaseProviderPlanSerializer.Meta.fields + ("offering",)
        protected_fields = ("offering",)
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
            },
            "offering": {
                "lookup_field": "uuid",
                "view_name": "marketplace-provider-offering-detail",
            },
        }

    def validate(self, attrs):
        if not self.instance:
            offering = attrs["offering"]
            if not has_permission(
                self.context["request"],
                PermissionEnum.CREATE_OFFERING_PLAN,
                offering.customer,
            ):
                raise PermissionDenied()
            # Creation is guarded here rather than by an action validator:
            # ActionsViewSet runs those for detail actions and update alone.
            if not catalog_utils.offering_owns_pricing(offering):
                raise ValidationError(
                    {
                        "offering": _(
                            "This offering is a child offering, so its plans "
                            "belong to the parent."
                        )
                    }
                )
        else:
            validate_plan_unit_in_use(self.instance, attrs)
        return attrs

    def create(self, validated_data):
        if self.instance:
            offering = self.instance.offering
        else:
            offering = validated_data.pop("offering")
        return create_plan(offering, validated_data)

    def update(self, instance, validated_data):
        update_plan_details(instance, validated_data)
        return instance


class NestedScreenshotSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Screenshot
        fields = ("name", "uuid", "description", "image", "thumbnail", "created")


class NestedOfferingFileSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.OfferingFile
        fields = (
            "name",
            "created",
            "file",
        )


# Who ScreenshotSerializer.validate lets add a screenshot. Change the two
# together.
SCREENSHOT_CREATE_ACCESS = access.custom(
    f"Staff, or who holds {PermissionEnum.CREATE_OFFERING_SCREENSHOT.value} on "
    "the organization of the offering named in the request."
)


class ScreenshotSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    class Meta:
        model = models.Screenshot
        fields = (
            "url",
            "uuid",
            "name",
            "created",
            "description",
            "image",
            "thumbnail",
            "offering",
            "customer_uuid",
        )
        protected_fields = ("offering", "image")
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
            "offering": {
                "lookup_field": "uuid",
                "view_name": "marketplace-provider-offering-detail",
            },
        }

    customer_uuid = serializers.UUIDField(
        read_only=True, source="offering.customer.uuid"
    )

    def validate(self, attrs):
        # An update is checked by ScreenshotViewSet.update_permissions.
        if not self.instance and not has_permission(
            self.context["request"],
            PermissionEnum.CREATE_OFFERING_SCREENSHOT,
            attrs["offering"].customer,
        ):
            raise PermissionDenied()
        return attrs


FIELD_TYPES = (
    "boolean",
    "integer",
    "money",
    "string",
    "text",
    "html_text",
    "select_string",
    "select_string_multi",
    "select_openstack_tenant",
    "select_multiple_openstack_tenants",
    "select_openstack_instance",
    "select_multiple_openstack_instances",
    "date",
    "time",
    "conditional_cascade",
    "component_multiplier",
    "component_formula",
    "component_sum",
    K8S_CLUSTER_CONFIG_FIELD_TYPE,
    K8S_EGRESS_RULES_FIELD_TYPE,
    "storage_folder_manager",
    CIDR_FIELD_TYPE,
    IPSEC_VPN_CONFIG_FIELD_TYPE,
    SECRET_FIELD_TYPE,
)


# Storage folder permission choices - exported via OpenAPI as StorageFolderPermissionEnum
STORAGE_FOLDER_PERMISSIONS = (
    ("2770", "2770 - Group write, setgid (recommended for shared projects)"),
    ("2775", "2775 - Group write, world read, setgid"),
    ("2777", "2777 - Full access, setgid (least secure)"),
    ("770", "770 - Group write, no setgid"),
    ("775", "775 - Group write, world read, no setgid"),
    ("777", "777 - Full access, no setgid"),
)


K8S_LOAD_BALANCER_MODES = (
    ("required", "Always included"),
    ("optional", "Customer chooses"),
    ("disabled", "Not offered"),
)


class CascadeStepSerializer(serializers.Serializer):
    name = serializers.CharField()
    label = serializers.CharField()
    type = serializers.ChoiceField(choices=["select_string", "select_string_multi"])
    depends_on = serializers.CharField(required=False)
    choices = serializers.JSONField(required=False)  # JSON string or parsed data
    choices_map = serializers.JSONField(required=False)  # JSON string or parsed data

    def validate(self, attrs):
        import json

        errors = {}

        # Parse and validate choices if provided
        if attrs.get("choices"):
            choices_raw = attrs["choices"]
            # Handle both JSON string and already parsed data
            if isinstance(choices_raw, str):
                try:
                    choices_data = json.loads(choices_raw)
                except json.JSONDecodeError:
                    errors["choices"] = "choices must be valid JSON"
                    choices_data = None
            else:
                # Already parsed (from JSONField)
                choices_data = choices_raw

            if choices_data is not None:
                if not isinstance(choices_data, list):
                    errors["choices"] = "choices must be a JSON array"
                else:
                    for i, choice in enumerate(choices_data):
                        if (
                            not isinstance(choice, dict)
                            or "value" not in choice
                            or "label" not in choice
                        ):
                            errors["choices"] = (
                                f"Choice {i + 1} must be an object with 'value' and 'label' properties"
                            )
                            break
                        # Convert value to string for JSON serialization consistency
                        choice["value"] = str(choice["value"])
                    if "choices" not in errors:
                        attrs["choices"] = choices_data

        # Parse and validate choices_map if provided
        if attrs.get("choices_map"):
            choices_map_raw = attrs["choices_map"]
            # Handle both JSON string and already parsed data
            if isinstance(choices_map_raw, str):
                try:
                    choices_map_data = json.loads(choices_map_raw)
                except json.JSONDecodeError:
                    errors["choices_map"] = "choices_map must be valid JSON"
                    choices_map_data = None
            else:
                # Already parsed (from JSONField)
                choices_map_data = choices_map_raw

            if choices_map_data is not None:
                if not isinstance(choices_map_data, dict):
                    errors["choices_map"] = (
                        'choices_map must be a JSON object mapping parent values to choice arrays, e.g. {"parent1": [{"value": "child1", "label": "Child 1"}]}'
                    )
                else:
                    for key, value in choices_map_data.items():
                        if not isinstance(value, list):
                            errors["choices_map"] = (
                                f"choices_map['{key}'] must be an array"
                            )
                            break
                        for j, choice in enumerate(value):
                            if (
                                not isinstance(choice, dict)
                                or "value" not in choice
                                or "label" not in choice
                            ):
                                errors["choices_map"] = (
                                    f"Choice {j + 1} in choices_map['{key}'] must be an object with 'value' and 'label' properties"
                                )
                                break
                            # Convert value to string for JSON serialization consistency
                            choice["value"] = str(choice["value"])
                        if "choices_map" in errors:
                            break
                    if "choices_map" not in errors:
                        attrs["choices_map"] = choices_map_data

        # Validate required fields
        if attrs.get("depends_on") and not attrs.get("choices_map"):
            errors["choices_map"] = (
                "choices_map is required when depends_on is specified"
            )
        if not attrs.get("depends_on") and not attrs.get("choices"):
            errors["choices"] = "choices is required when depends_on is not specified"

        if errors:
            raise serializers.ValidationError(errors)

        return attrs


class StringKeyListField(serializers.ListField):
    """ListField that converts integer error keys to strings for JSON serialization"""

    def run_validation(self, data=serializers.empty):
        try:
            return super().run_validation(data)
        except serializers.ValidationError as exc:
            # Convert any integer keys in error details to strings
            if hasattr(exc, "detail") and isinstance(exc.detail, dict):
                detail = {}
                for key, value in exc.detail.items():
                    detail[str(key)] = value
                raise serializers.ValidationError(detail)
            raise


class CascadeConfigSerializer(serializers.Serializer):
    steps = StringKeyListField(child=CascadeStepSerializer())

    def validate(self, attrs):
        steps = attrs.get("steps", [])

        if not steps:
            raise serializers.ValidationError(
                {"steps": "At least one step is required"}
            )

        # Collect all validation errors for better error reporting
        errors = {}

        step_names = []
        for i, step in enumerate(steps):
            step_name = step.get("name")
            if step_name:
                step_names.append(step_name)

        # Check for unique step names
        if len(step_names) != len(set(step_names)):
            errors["steps"] = "Step names must be unique"

        # Validate dependencies exist and are not circular
        for i, step in enumerate(steps):
            depends_on = step.get("depends_on")
            if depends_on:
                # Check if dependency exists in previous steps
                if depends_on not in [
                    s.get("name") for s in steps[:i] if s.get("name")
                ]:
                    errors["steps"] = (
                        f"Step '{step.get('name', f'step_{i}')}' depends on '{depends_on}' which must be defined earlier"
                    )
                    break

        if errors:
            raise serializers.ValidationError(errors)

        return attrs


class K8sDefaultConfigurationSerializer(serializers.Serializer):
    """Serializer for Kubernetes cluster default configuration options"""

    # Controller node defaults
    default_controller_vcpus = serializers.IntegerField(
        min_value=1, max_value=64, required=False
    )
    default_controller_ram_gb = serializers.IntegerField(
        min_value=1, max_value=128, required=False
    )
    default_controller_system_disk_gb = serializers.IntegerField(
        min_value=1, max_value=500, required=False
    )
    default_controller_etcd_disk_gb = serializers.IntegerField(
        min_value=1, max_value=1000, required=False
    )

    # Load balancer defaults
    default_lb_vcpus = serializers.IntegerField(
        min_value=1, max_value=32, required=False
    )
    default_lb_ram_gb = serializers.IntegerField(
        min_value=1, max_value=256, required=False
    )
    default_lb_system_disk_gb = serializers.IntegerField(
        min_value=1, max_value=500, required=False
    )
    default_lb_logs_disk_gb = serializers.IntegerField(
        min_value=1, max_value=2000, required=False
    )
    load_balancer_mode = serializers.ChoiceField(
        choices=K8S_LOAD_BALANCER_MODES,
        required=False,
        help_text="Whether clusters get a load balancer: always (required), "
        "at the customer's choice (optional) or never (disabled). "
        "Treated as required when omitted.",
    )
    topology_mode = serializers.ChoiceField(
        choices=K8S_TOPOLOGY_MODES,
        required=False,
        help_text="Cluster topology: one site with three controllers "
        "(1-datacenter), three sites with one controller each (3-datacenter) "
        "or the customer's pick (customer_choice). Treated as customer_choice "
        "when omitted.",
    )

    # Worker node requirements
    minimal_worker_vcpus = serializers.IntegerField(
        min_value=1, max_value=32, required=False
    )
    minimal_worker_ram_gb = serializers.IntegerField(
        min_value=1, max_value=64, required=False
    )

    # Volume defaults
    default_worker_data_disk_gb = serializers.IntegerField(
        min_value=1, max_value=10000, required=False
    )
    default_storage_data_disk_gb = serializers.IntegerField(
        min_value=1, max_value=10000, required=False
    )
    default_storage_san_disk_gb = serializers.IntegerField(
        min_value=1, max_value=50000, required=False
    )

    # Configuration options
    available_kubernetes_versions = serializers.CharField(
        required=False,
        help_text="Comma-separated list of Kubernetes versions (e.g., 1.32.0,1.33.0,1.34.0)",
        allow_blank=True,
    )

    # Egress policy
    egress_rules_enabled = serializers.BooleanField(
        required=False,
        help_text="Whether customers may restrict the cluster's outbound traffic "
        "to a list of destinations (egress_rules). Off when omitted.",
    )
    egress_domain_rules_allowed = serializers.BooleanField(
        required=False,
        help_text="Whether customers' egress rules may name domains; otherwise "
        "only networks (CIDR). Off when omitted.",
    )
    egress_baseline_rules = serializers.ListField(
        child=K8sEgressRuleSerializer(),
        required=False,
        help_text="Destinations every cluster of the offering may reach, such as "
        "DNS, NTP and image registries. Shown to customers read-only; once a "
        "cluster has any egress rule, outbound traffic is allowed to these and "
        "to the customer's destinations only.",
    )

    infrastructure_mode = serializers.ChoiceField(
        choices=K8S_INFRASTRUCTURE_MODES,
        required=False,
        help_text="Who picks the OpenStack infrastructure of each site: the "
        "customer, from the tenant offerings they can order (customer_choice), "
        "or the provider, in fixed_openstack_offerings (provider_fixed). "
        "Treated as customer_choice when omitted.",
    )
    fixed_openstack_offerings = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField()),
        required=False,
        help_text="With provider_fixed: the UUIDs of the OpenStack tenant "
        "offerings a cluster is deployed to, per topology, in site order. "
        '"1-datacenter" takes one, "3-datacenter" three; every topology the '
        "option allows needs its list.",
    )

    def validate_available_kubernetes_versions(self, value):
        """Validate Kubernetes version format"""
        if not value or not value.strip():
            return value

        versions = [v.strip() for v in value.split(",") if v.strip()]
        if not versions:
            return value

        # Validate version format (x.y.z)
        import re

        version_pattern = re.compile(r"^\d+\.\d+\.\d+$")
        invalid_versions = [v for v in versions if not version_pattern.match(v)]

        if invalid_versions:
            raise serializers.ValidationError(
                {
                    "available_kubernetes_versions": f"Invalid Kubernetes version format(s): {', '.join(invalid_versions)}. Expected format: x.y.z"
                }
            )

        return value


class K8sSitesQuerySerializer(serializers.Serializer):
    option = serializers.CharField(
        help_text="Name of the offering's k8s_cluster_config order option."
    )
    topology = serializers.ChoiceField(
        choices=list(K8S_TOPOLOGY_DATACENTER_COUNTS),
        help_text="The cluster topology whose sites to list.",
    )


class K8sSiteSerializer(serializers.Serializer):
    uuid = serializers.CharField(help_text="UUID of the OpenStack tenant offering.")
    name = serializers.CharField()


class K8sSiteFlavorSerializer(serializers.Serializer):
    offering_uuid = serializers.CharField(
        help_text="UUID of the site's OpenStack tenant offering."
    )
    flavor_uuid = serializers.CharField(help_text="UUID of the flavor on that site.")


class K8sCommonFlavorSerializer(serializers.Serializer):
    name = serializers.CharField()
    cores = serializers.IntegerField()
    ram = serializers.IntegerField(help_text="RAM in MiB.")
    disk = serializers.IntegerField(
        help_text="Root disk in MiB; the smallest among the sites."
    )
    sites = K8sSiteFlavorSerializer(
        many=True, help_text="The flavor of every site, in site order."
    )


class K8sSitesSerializer(serializers.Serializer):
    sites = K8sSiteSerializer(many=True, help_text="The sites, in order.")
    flavors = K8sCommonFlavorSerializer(
        many=True,
        help_text="Flavors every site has under one name with the same vCPUs "
        "and RAM, smallest first.",
    )


class OptionDefaultConfigsSerializer(
    K8sDefaultConfigurationSerializer,
    CidrOptionPolicySerializer,
    SecretPolicySerializer,
):
    """The policy of an option, by its type.

    Kubernetes options take the cluster defaults; a cidr option the network
    rules; a secret option the secret rules; an ipsec_vpn_config option the
    VPN rules below. Keys of another type are dropped when the offering is
    saved.
    """

    # IPsec VPN policy (ipsec_vpn_config)
    ikev1_allowed = serializers.BooleanField(
        required=False, help_text=_("Whether IKEv1 is accepted. Off when omitted.")
    )
    allow_private_peer = serializers.BooleanField(
        required=False,
        help_text=_(
            "Whether the customer's gateway may have a private, loopback, "
            "link-local, multicast, reserved or CGNAT address. Off when omitted."
        ),
    )
    provider_gateway_ip = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=_("The provider's end of new tunnels: its gateway's IP address."),
    )
    provider_local_subnets = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_("The provider's end of new tunnels: the networks behind it."),
    )
    remote_subnets = CidrPolicySerializer(
        required=False,
        help_text=_("Rules for the networks behind the customer's gateway."),
    )
    no_overlap_with = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_(
            "Names of cidr options whose networks the remote subnets must not "
            "overlap. A resource option may name order options too."
        ),
    )
    phase1 = IpsecPhase1PolicySerializer(
        required=False, help_text=_("Allowed IKE (phase 1) proposals and defaults.")
    )
    phase2 = IpsecPhase2PolicySerializer(
        required=False, help_text=_("Allowed ESP (phase 2) proposals and defaults.")
    )

    def validate(self, attrs):
        # Checked by OptionFieldSerializer, which knows the option's type.
        return attrs


# The policy keys of each option type that has its own.
OPTION_POLICY_KEYS = {
    CIDR_FIELD_TYPE: (CIDR_POLICY_KEYS, validate_cidr_policy),
    IPSEC_VPN_CONFIG_FIELD_TYPE: (IPSEC_POLICY_KEYS, validate_ipsec_policy),
    SECRET_FIELD_TYPE: (SECRET_POLICY_KEYS, validate_secret_policy),
}


class ComponentMultiplierConfigSerializer(serializers.Serializer):
    component_type = serializers.CharField()
    factor = serializers.IntegerField(min_value=1)
    min_limit = serializers.IntegerField(min_value=0, required=False)
    max_limit = serializers.IntegerField(min_value=0, required=False)

    def validate(self, attrs):
        min_limit = attrs.get("min_limit")
        max_limit = attrs.get("max_limit")

        if min_limit is not None and max_limit is not None and min_limit > max_limit:
            raise serializers.ValidationError(
                "min_limit cannot be greater than max_limit"
            )

        return attrs


class ComponentFormulaTargetSerializer(serializers.Serializer):
    component_type = serializers.CharField()
    formula = serializers.CharField(
        max_length=derived_limits.MAX_FORMULA_LENGTH,
        help_text=_(
            "Expression over input, numbers, + - * / and parentheses, "
            "for example input * 2 * 0.25."
        ),
    )

    def validate_formula(self, value):
        try:
            derived_limits.parse_formula(value)
        except derived_limits.FormulaError as e:
            raise serializers.ValidationError(str(e))
        return value


class ComponentFormulaConfigSerializer(serializers.Serializer):
    targets = ComponentFormulaTargetSerializer(
        many=True,
        allow_empty=False,
        help_text=_("Limit components set from the value the customer enters."),
    )


class ComponentSumConfigSerializer(serializers.Serializer):
    target_component = serializers.CharField(
        help_text=_("Limit component whose quantity is the sum.")
    )
    components = serializers.ListField(
        child=serializers.CharField(),
        allow_empty=False,
        help_text=_("Limit components added together."),
    )


class DisplayLimitConfigSerializer(serializers.Serializer):
    component_type = serializers.CharField(
        help_text=_("Usage-based component whose limit the option's value is shown as.")
    )


class StorageDataTypeSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()


class StorageFolderConfigSerializer(serializers.Serializer):
    component_type = serializers.CharField(required=True)
    default_hard_quota_multiplier = serializers.FloatField(default=1.0, min_value=1.0)
    inode_soft_multiplier = serializers.IntegerField(default=7000, min_value=1)
    inode_hard_multiplier = serializers.IntegerField(default=10000, min_value=1)
    storage_data_types = StorageDataTypeSerializer(many=True, required=True)
    default_permission = serializers.ChoiceField(
        choices=STORAGE_FOLDER_PERMISSIONS,
        default="2770",
        help_text="Default permission to auto-select",
    )

    def validate_component_type(self, value):
        # Component type validation will be handled at the offering level
        return value

    def validate(self, attrs):
        storage_data_types = attrs.get("storage_data_types", [])

        if not storage_data_types:
            raise serializers.ValidationError(
                {"storage_data_types": "At least one storage data type is required"}
            )

        # Validate unique keys for storage data types
        data_type_keys = [dt.get("key") for dt in storage_data_types if dt.get("key")]
        if len(data_type_keys) != len(set(data_type_keys)):
            raise serializers.ValidationError(
                {"storage_data_types": "Storage data type keys must be unique"}
            )

        # Validate inode multipliers
        soft_multiplier = attrs.get("inode_soft_multiplier")
        hard_multiplier = attrs.get("inode_hard_multiplier")
        if soft_multiplier and hard_multiplier and hard_multiplier < soft_multiplier:
            raise serializers.ValidationError(
                {
                    "inode_hard_multiplier": "Hard inode multiplier cannot be less than soft inode multiplier"
                }
            )

        return attrs


class OptionValidatorSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=["gt", "gte", "lt", "lte"])
    target_field = serializers.CharField()


@extend_schema_field({"oneOf": [{"type": "boolean"}, {"type": "string"}]})
class OptionVisibleIfValueField(serializers.Field):
    """A value an option must have for a dependent option to be shown."""

    def to_internal_value(self, data):
        if not isinstance(data, bool | str):
            raise serializers.ValidationError(_("Must be a boolean or a string."))
        return data

    def to_representation(self, value):
        return value


class OptionVisibleIfSerializer(serializers.Serializer):
    field = serializers.CharField(
        help_text=_("Key of an earlier option whose value controls visibility.")
    )
    values = serializers.ListField(
        child=OptionVisibleIfValueField(),
        allow_empty=False,
        help_text=_(
            "The option is shown when the referenced option has one of these values. "
            "For a multi-select option, when any of its selected values is listed."
        ),
    )


# Option types whose value can be required to be unique across an offering.
UNIQUE_OPTION_FIELD_TYPES = ("string", "text", "integer", "select_string")


class OptionTransformSerializer(serializers.Serializer):
    prefix = serializers.CharField(
        required=False,
        allow_blank=True,
        # Whitespace is part of what is added.
        trim_whitespace=False,
        max_length=MAX_TRANSFORM_AFFIX_LENGTH,
        help_text=_("Text added before the value."),
    )
    suffix = serializers.CharField(
        required=False,
        allow_blank=True,
        trim_whitespace=False,
        max_length=MAX_TRANSFORM_AFFIX_LENGTH,
        help_text=_("Text added after the value."),
    )
    case = serializers.ChoiceField(
        choices=TRANSFORM_CASES,
        required=False,
        allow_blank=True,
        help_text=_(
            "Convert the part the user typed to lower or upper case. "
            "The prefix and suffix are kept as written."
        ),
    )

    def validate(self, attrs):
        # A cleared field arrives as a blank string and means "none".
        return {key: value for key, value in attrs.items() if value != ""}


class OptionFieldSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=FIELD_TYPES)
    label = serializers.CharField()
    help_text = serializers.CharField(required=False)
    required = serializers.BooleanField(default=False)
    choices = serializers.ListField(child=serializers.CharField(), required=False)
    default = serializers.CharField(required=False)
    min = serializers.IntegerField(required=False)
    max = serializers.IntegerField(required=False)
    cascade_config = CascadeConfigSerializer(required=False)
    component_multiplier_config = ComponentMultiplierConfigSerializer(required=False)
    component_formula_config = ComponentFormulaConfigSerializer(required=False)
    component_sum_config = ComponentSumConfigSerializer(required=False)
    display_limit_config = DisplayLimitConfigSerializer(
        required=False,
        help_text=_(
            "Show this option's value as the limit of a usage-based component. "
            "Only for integer resource options; the value is not billed or enforced."
        ),
    )
    storage_folder_config = StorageFolderConfigSerializer(required=False)
    default_configs = OptionDefaultConfigsSerializer(required=False)
    k8s_config_option = serializers.CharField(
        read_only=True,
        help_text=_(
            "For a k8s_egress_rules resource option: the Kubernetes cluster "
            "order option it pairs with. Set by the server."
        ),
    )
    validators = serializers.ListField(
        child=OptionValidatorSerializer(), required=False
    )
    visible_if = OptionVisibleIfSerializer(
        required=False,
        help_text=_("Show this option only when another option has a given value."),
    )
    unique = serializers.BooleanField(
        required=False,
        help_text=_(
            "The value must not be used by another non-terminated resource "
            "of this offering. Only for string, text, integer and "
            "select_string options."
        ),
    )
    pattern = serializers.CharField(
        required=False,
        allow_blank=True,
        # Whitespace is part of what a pattern matches.
        trim_whitespace=False,
        max_length=MAX_PATTERN_LENGTH,
        help_text=_(
            "Regular expression the whole value must match. "
            "Only for string and text options. Use syntax common to Python "
            "and JavaScript, so the order form can check it too; \\w, \\d, "
            "\\s and \\b match ASCII characters only. Blank means no pattern."
        ),
    )
    pattern_error = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text=_("Error shown when the value does not match the pattern."),
    )
    transform = OptionTransformSerializer(
        required=False,
        allow_null=True,
        help_text=_(
            "Rewrite the value before it is stored: add a prefix or suffix, "
            "or change its case. Only for string and text options. The "
            "pattern is checked against the value the user typed. A value "
            "that already carries the prefix or suffix does not get it twice."
        ),
    )

    def validate(self, attrs):
        field_type = attrs.get("type")
        self._validate_pattern(attrs)
        self._validate_transform(attrs)
        self._validate_default_configs(attrs)
        if field_type == SECRET_FIELD_TYPE and attrs.get("default"):
            # It would be stored in plain text in the offering.
            raise serializers.ValidationError(
                {"default": _("A secret option has no default value.")}
            )

        if attrs.get("unique") and field_type not in UNIQUE_OPTION_FIELD_TYPES:
            raise serializers.ValidationError(
                {
                    "unique": _(
                        "Only string, text, integer and select_string "
                        "options can be unique."
                    )
                }
            )

        if field_type == "conditional_cascade":
            if not attrs.get("cascade_config"):
                raise serializers.ValidationError(
                    "cascade_config is required for conditional_cascade type"
                )

        if field_type == "component_multiplier":
            if not attrs.get("component_multiplier_config"):
                raise serializers.ValidationError(
                    "component_multiplier_config is required for component_multiplier type"
                )

        if field_type == "component_sum":
            if not attrs.get("component_sum_config"):
                raise serializers.ValidationError(
                    "component_sum_config is required for component_sum type"
                )

        if field_type == "storage_folder_manager":
            if not attrs.get("storage_folder_config"):
                raise serializers.ValidationError(
                    "storage_folder_config is required for storage_folder_manager type"
                )

        if field_type == K8S_CLUSTER_CONFIG_FIELD_TYPE and k8s_sites.is_provider_fixed(
            attrs.get("default_configs")
        ):
            try:
                attrs["default_configs"][k8s_sites.FIXED_SITES_KEY] = (
                    k8s_sites.validate_fixed_sites_policy(attrs["default_configs"])
                )
            except serializers.ValidationError as e:
                raise serializers.ValidationError({"default_configs": e.detail})

        if field_type == K8S_CLUSTER_CONFIG_FIELD_TYPE:
            # default_configs is optional for K8s config types
            # When not provided, the frontend will show configuration warnings
            pass

        return attrs

    def _validate_pattern(self, attrs):
        # A cleared field arrives as a blank string and means "none".
        for key in ("pattern", "pattern_error"):
            if attrs.get(key) == "":
                del attrs[key]
        pattern = attrs.get("pattern")
        if not pattern:
            if attrs.get("pattern_error"):
                raise serializers.ValidationError(
                    {"pattern_error": _("pattern_error requires a pattern.")}
                )
            return
        if attrs.get("type") not in PATTERN_FIELD_TYPES:
            raise serializers.ValidationError(
                {"pattern": _("A pattern is only allowed for string and text options.")}
            )
        try:
            compile_option_pattern(pattern)
        except regex.error as e:
            raise serializers.ValidationError(
                {"pattern": _("Invalid regular expression: %s") % e}
            )
        # This only checks the pattern against the default value, so it is not
        # a guard against catastrophic backtracking: such a pattern passes here
        # and is stopped by the timeout when an order is validated.
        default = attrs.get("default")
        if not default:
            return
        # The pattern describes the part the user types, so a default that
        # already carries the transform's prefix or suffix is checked without.
        default = strip_option_affixes(attrs.get("transform") or {}, default)
        try:
            default_matches = option_pattern_matches(pattern, default)
        except TimeoutError:
            raise serializers.ValidationError(
                {"default": _("The pattern is too slow to check the default value.")}
            )
        if not default_matches:
            raise serializers.ValidationError(
                {"default": _("The default value does not match the pattern.")}
            )

    def _validate_default_configs(self, attrs):
        """Keep the policy keys of the option's type, checked."""
        configs = attrs.get("default_configs")
        if configs is None:
            return
        keys, check = OPTION_POLICY_KEYS.get(attrs.get("type"), ((), None))
        if check is None:
            # Other types keep what they always had: the Kubernetes keys.
            others = {
                key
                for type_keys, _check in OPTION_POLICY_KEYS.values()
                for key in type_keys
            }
            attrs["default_configs"] = {
                key: value for key, value in configs.items() if key not in others
            }
            return
        try:
            attrs["default_configs"] = check(
                {key: value for key, value in configs.items() if key in keys}
            )
        except serializers.ValidationError as e:
            raise serializers.ValidationError({"default_configs": e.detail})

    def _validate_transform(self, attrs):
        if "transform" in attrs and not attrs["transform"]:
            # Cleared, or every key blank.
            del attrs["transform"]
            return
        if "transform" in attrs and attrs.get("type") not in TRANSFORM_FIELD_TYPES:
            raise serializers.ValidationError(
                {
                    "transform": _(
                        "A transform is only allowed for string and text options."
                    )
                }
            )


class OfferingOptionsSerializer(serializers.Serializer):
    order = serializers.ListField(child=serializers.CharField())
    options = serializers.DictField(child=OptionFieldSerializer())

    def __init__(self, *args, for_resource=False, **kwargs):
        # Resource options: a component_formula there pairs with the order
        # option of the same key and takes its formulas from it, which only
        # the offering, holding both lists, can check.
        self.for_resource = for_resource
        super().__init__(*args, **kwargs)

    def validate(self, attrs):
        options = attrs.get("options", {})
        self._validate_visible_if(options, attrs.get("order") or [])
        if not self.for_resource:
            for name, option in options.items():
                if option.get("type") == derived_limits.FORMULA_TYPE and not (
                    option.get("component_formula_config")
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
            display_limits.validate_order_options(options)
            k8s_egress.validate_order_options(options)
            network_options.validate_option_references(options)
        else:
            display_limits.validate_resource_options(options)
        for name, option in options.items():
            validators = option.get("validators")
            if not validators:
                continue

            for validator in validators:
                target_field = validator.get("target_field")
                if target_field:
                    if target_field not in options:
                        raise serializers.ValidationError(
                            {
                                "options": _(
                                    "Target field %(target)s for option %(name)s not found in options."
                                )
                                % {"target": target_field, "name": name}
                            }
                        )

                    target_type = options[target_field].get("type")
                    if target_type not in ["integer", "money"]:
                        raise serializers.ValidationError(
                            {
                                "options": _(
                                    "Target field %(target)s for option %(name)s must be integer or money."
                                )
                                % {"target": target_field, "name": name}
                            }
                        )
        return attrs

    def _validate_visible_if(self, options, order):
        positions = {key: index for index, key in enumerate(order)}
        for name, option in options.items():
            rule = option.get("visible_if")
            if not rule:
                continue
            field = rule["field"]
            params = {"field": field, "name": name}
            if field not in options:
                raise self._visible_if_error(
                    _("Option %(field)s referenced by option %(name)s is not found."),
                    params,
                )
            if (
                field not in positions
                or name not in positions
                or positions[field] >= positions[name]
            ):
                raise self._visible_if_error(
                    _(
                        "Option %(field)s referenced by option %(name)s "
                        "must appear earlier in order."
                    ),
                    params,
                )
            parent = options[field]
            parent_type = parent.get("type")
            if parent_type not in VISIBLE_IF_FIELD_TYPES:
                raise self._visible_if_error(
                    _(
                        "Option %(field)s referenced by option %(name)s must be "
                        "a boolean, select_string or select_string_multi option."
                    ),
                    params,
                )
            values = rule["values"]
            if parent_type == "boolean":
                valid = all(isinstance(value, bool) for value in values)
            else:
                choices = parent.get("choices") or []
                valid = all(
                    isinstance(value, str) and value in choices for value in values
                )
            if not valid:
                raise self._visible_if_error(
                    _(
                        "Values of the visibility rule of option %(name)s "
                        "are not valid for option %(field)s."
                    ),
                    params,
                )

    @staticmethod
    def _visible_if_error(message, params):
        return serializers.ValidationError({"options": message % params})


class LimitsField(serializers.DictField):
    """Component limits, from a JSON body or from a multipart one.

    A request that carries a file is sent as multipart/form-data, and clients
    (the generated SDK among them) send a nested object there as a JSON string
    under the field's own name. DRF's DictField reads that key as an explicit
    empty dict and drops its value, so the limits a purchase order was uploaded
    with vanished from the order. The DRF form encoding (``limits.<type>=<n>``)
    is still read as before.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("child", LimitValueField(min_value=0))
        super().__init__(**kwargs)

    def get_value(self, dictionary):
        if html.is_html_input(dictionary) and self.field_name in dictionary:
            value = dictionary.get(self.field_name)
            if isinstance(value, str) and value.strip():
                try:
                    return json.loads(value)
                except (ValueError, RecursionError):
                    # Left to to_internal_value, which rejects a non-dict.
                    return value
        return super().get_value(dictionary)


class LimitBoundField(serializers.DecimalField):
    """A component's limit bound: min, max, default, cap or quota threshold.

    Stored as Decimal so a component that accepts a fractional limit can also
    describe one, but rendered as a JSON number rather than DRF's default
    decimal string. A string here would be a silent break: homeport tests these
    bounds for truthiness, and "0.00" is truthy where 0 is not.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("max_digits", 20)
        kwargs.setdefault("decimal_places", MAX_LIMIT_DECIMAL_PLACES)
        kwargs.setdefault("coerce_to_string", False)
        super().__init__(**kwargs)

    def to_representation(self, value):
        # Whole bounds keep rendering as 10 rather than 10.0, so payloads for
        # integer-only components are unchanged.
        return LimitValueField._narrow(super().to_representation(value))


class OfferingComponentSerializer(serializers.ModelSerializer):
    offering_uuid = serializers.ReadOnlyField(source="offering.uuid")
    spending_limit_periods = serializers.DictField(
        child=SpendingLimitBoundsSerializer(),
        required=False,
        help_text=(
            "Periods (day, week, month, quarter, year, total) for which customers "
            "can set a spending limit on this usage-based component; total counts "
            "all the usage since the resource started and never resets. Day and "
            "week need the integration to report usage per day. Empty when "
            "customers cannot set spending limits."
        ),
    )
    factor = serializers.SerializerMethodField()
    overage_component = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.OfferingComponent.objects.all(),
        required=False,
        allow_null=True,
    )

    class Meta:
        model = models.OfferingComponent
        fields = (
            "uuid",
            "offering_uuid",
            "billing_type",
            "type",
            "name",
            "description",
            "measured_unit",
            "unit_factor",
            "limit_period",
            "limit_amount",
            "limit_decimal_places",
            "article_code",
            "max_value",
            "min_value",
            "max_available_limit",
            "limit_increase_only",
            "is_boolean",
            "default_limit",
            "spending_limit_periods",
            "factor",
            "is_builtin",
            "is_prepaid",
            "overage_component",
            "min_prepaid_duration",
            "max_prepaid_duration",
            "prepaid_duration_step",
            "min_renewal_duration",
            "max_renewal_duration",
            "renewal_duration_step",
        )
        extra_kwargs = {
            "billing_type": {"required": True},
            "limit_period": {"allow_null": True},
        }

    # Declared rather than inferred, so the bounds stay JSON numbers instead of
    # the decimal strings a ModelSerializer would produce for these columns.
    limit_amount = LimitBoundField(required=False, allow_null=True)
    max_value = LimitBoundField(required=False, allow_null=True)
    min_value = LimitBoundField(required=False, allow_null=True)
    max_available_limit = LimitBoundField(required=False, allow_null=True)
    default_limit = LimitBoundField(required=False, allow_null=True)

    def validate(self, attrs):
        if "limit_period" not in attrs or not attrs["limit_period"]:
            # On update, preserve the existing value when limit_period is
            # omitted or sent empty/null; only default to MONTH on create.
            if self.instance is not None:
                attrs["limit_period"] = self.instance.limit_period
            else:
                attrs["limit_period"] = LimitPeriods.MONTH
        if attrs.get("is_boolean"):
            attrs["min_value"] = 0
            attrs["max_value"] = 1
            attrs["limit_period"] = LimitPeriods.MONTH
            attrs["limit_amount"] = None
            # A checkbox is on or off; a precision here would be meaningless.
            attrs["limit_decimal_places"] = 0
        if (
            self.instance
            and self.instance.offering.type == OPENSTACK_TENANT_OFFERING
            and self.instance.is_builtin
        ):
            protected_fields = set(attrs.keys()) & {
                "type",
                "name",
                "measured_unit",
            }
            if protected_fields:
                raise serializers.ValidationError(
                    "Built-in OpenStack offering component type, name and unit are not editable."
                )
        if self.instance:
            # On create the offering is only known to the caller, which checks
            # there; see create_offering_component and create_offering_components.
            utils.validate_component_precision_is_supported(
                self.instance.offering.type,
                attrs.get("limit_decimal_places", self.instance.limit_decimal_places),
            )
        self._validate_prepaid(attrs)
        self._validate_spending_limit_periods(attrs)

        return attrs

    def _validate_spending_limit_periods(self, attrs):
        instance = self.instance
        periods = attrs.get(
            "spending_limit_periods",
            instance.spending_limit_periods if instance else {},
        )
        billing_type = attrs.get(
            "billing_type", instance.billing_type if instance else None
        )
        try:
            periods = spending_limits.validate_component_periods(periods, billing_type)
        except serializers.ValidationError as error:
            raise serializers.ValidationError({"spending_limit_periods": error.detail})
        if periods and instance:
            # A resource option already shows its quota as this component's
            # limit; a second, customer-set ceiling would compete with it.
            option = display_limits.display_limit_options(
                instance.offering.resource_options
            ).get(instance.type)
            if option:
                raise serializers.ValidationError(
                    {
                        "spending_limit_periods": _(
                            "Resource option %s is shown as the limit of this "
                            "component, so it cannot take spending limits."
                        )
                        % option
                    }
                )
        if "spending_limit_periods" in attrs or instance is None:
            attrs["spending_limit_periods"] = periods

    def _validate_prepaid_billing_type(self, attrs, is_prepaid):
        """Refuse a request that makes a component prepaid without one-time billing.

        Only a one-time charge is bought up front for the whole subscription:
        billing multiplies nothing else by the months ordered, so a prepaid
        component of another type is quoted a price it is never charged.
        Components that already combine the two are kept; only a request that
        creates the combination is refused.
        """
        billing_type = attrs.get(
            "billing_type", self.instance.billing_type if self.instance else None
        )
        if not is_prepaid or billing_type == BillingTypes.ONE_TIME:
            return
        creates_combination = (
            self.instance is None
            or not self.instance.is_prepaid
            or self.instance.billing_type != billing_type
        )
        if creates_combination:
            raise serializers.ValidationError(
                {"is_prepaid": _("Only one-time components can be prepaid.")}
            )

    def _validate_prepaid(self, attrs):
        # Determine the final state of 'is_prepaid'.
        # On update, if 'is_prepaid' is not in the request, use the existing value.
        # On create, if not provided, it defaults to False.
        if self.instance:
            is_prepaid = attrs.get("is_prepaid", self.instance.is_prepaid)
        else:
            is_prepaid = attrs.get("is_prepaid", False)

        overage_component = cast(
            models.OfferingComponent | None, attrs.get("overage_component")
        )

        self._validate_prepaid_billing_type(attrs, is_prepaid)

        if not is_prepaid:
            # Reject renewal/prepaid duration constraints if the component is not prepaid.
            # A null value means "no constraint" and is allowed even for non-prepaid components.
            for field in (
                "min_prepaid_duration",
                "max_prepaid_duration",
                "prepaid_duration_step",
                "min_renewal_duration",
                "max_renewal_duration",
                "renewal_duration_step",
            ):
                if attrs.get(field) is not None:
                    raise serializers.ValidationError(
                        {field: _("This field can only be set on prepaid components.")}
                    )

        # Cross-field validation for prepaid duration range
        min_prepaid = attrs.get("min_prepaid_duration")
        max_prepaid = attrs.get("max_prepaid_duration")
        if (
            min_prepaid is not None
            and max_prepaid is not None
            and min_prepaid > max_prepaid
        ):
            raise serializers.ValidationError(
                {
                    "min_prepaid_duration": _(
                        "Minimum prepaid duration must not exceed the maximum."
                    )
                }
            )

        # Cross-field validation for renewal duration range
        min_renewal = attrs.get("min_renewal_duration")
        max_renewal = attrs.get("max_renewal_duration")
        if (
            min_renewal is not None
            and max_renewal is not None
            and min_renewal > max_renewal
        ):
            raise serializers.ValidationError(
                {
                    "min_renewal_duration": _(
                        "Minimum renewal duration must not exceed the maximum."
                    )
                }
            )

        if overage_component:
            # Rule 1: The current component must be prepaid to have an overage component.
            if not is_prepaid:
                raise serializers.ValidationError(
                    {
                        "overage_component": _(
                            "An overage component can only be specified for prepaid components. "
                            "Please set 'is_prepaid' to true or remove the overage component."
                        )
                    }
                )

            # Rule 2: The linked overage component itself cannot be a prepaid component.
            if overage_component.is_prepaid:
                raise serializers.ValidationError(
                    {
                        "overage_component": _(
                            "The linked overage component cannot be a prepaid component itself."
                        )
                    }
                )

            # Rule 3: The overage component's billing type must be USAGE
            if overage_component.billing_type != BillingTypes.USAGE:
                raise serializers.ValidationError(
                    {
                        "overage_component": _(
                            "The linked overage component must have a billing type of 'usage'."
                        )
                    }
                )

    def create(self, validated_data):
        offering = validated_data.get("offering")

        if offering is not None:
            offering_type = validated_data["offering"].type
            component_type = validated_data["type"]

            is_builtin = component_type in [
                c.type for c in plugins.manager.get_components(offering_type)
            ]

            if is_builtin:
                raise serializers.ValidationError(
                    _("Cannot create a component of built-in type: %s" % component_type)
                )

            if offering.components.filter(type=component_type).exists():
                raise serializers.ValidationError(
                    _("Component %s already exists." % component_type)
                )

        return super().create(validated_data)

    def get_factor(self, offering_component: models.OfferingComponent) -> int | None:
        builtin_components = plugins.manager.get_components(
            offering_component.offering.type
        )
        for c in builtin_components:
            if c.type == offering_component.type:
                return c.factor


# Used only for OpenAPI schema generation
class UpdateOfferingComponent(OfferingComponentSerializer):
    uuid = serializers.UUIDField()

    def validate(self, attrs):
        attrs = super().validate(attrs)

        # Check for type uniqueness within the offering when type is being updated
        if "type" in attrs and self.instance:
            new_type = attrs["type"]
            current_type = self.instance.type

            # Only check uniqueness if type is actually changing
            if new_type != current_type:
                offering = self.instance.offering
                builtin_types = plugins.manager.get_component_types(offering.type)

                # Renaming a builtin away drops it from under the plugin, the same
                # as removing it; renaming onto one sidesteps the create check.
                if self.instance.is_builtin or current_type in builtin_types:
                    raise serializers.ValidationError(
                        {
                            "type": _(
                                "The type of a built-in component cannot be changed."
                            )
                        }
                    )
                if new_type in builtin_types:
                    raise serializers.ValidationError(
                        {
                            "type": _("Cannot use a built-in component type: %s")
                            % new_type
                        }
                    )

                existing_component = (
                    offering.components.filter(type=new_type)
                    .exclude(uuid=self.instance.uuid)
                    .first()
                )

                if existing_component:
                    raise serializers.ValidationError(
                        {
                            "type": f"Component with type '{new_type}' already exists in this offering."
                        }
                    )

        if self.instance:
            self._validate_derived_reference(attrs)
            self._validate_display_limit_reference(attrs)
        return attrs

    def _validate_display_limit_reference(self, attrs):
        # A resource option shown as this component's limit only makes sense
        # while the component is metered, not billed by limit.
        option = display_limits.display_limit_options(
            self.instance.offering.resource_options
        ).get(self.instance.type)
        if not option:
            return
        renamed = attrs.get("type", self.instance.type) != self.instance.type
        billing_type = attrs.get("billing_type", self.instance.billing_type)
        if renamed or billing_type != BillingTypes.USAGE:
            raise serializers.ValidationError(
                _(
                    "Component %(component)s is used by resource option %(option)s; "
                    "change or remove that option first."
                )
                % {"component": self.instance.type, "option": option}
            )

    def _validate_derived_reference(self, attrs):
        # An order option calculating this component's limit would otherwise
        # be left pointing at a component it can no longer set.
        options = (self.instance.offering.options or {}).get("options")
        option = derived_limits.referenced_components(options).get(self.instance.type)
        if not option:
            return
        renamed = attrs.get("type", self.instance.type) != self.instance.type
        billing_type = attrs.get("billing_type", self.instance.billing_type)
        if renamed or billing_type != BillingTypes.LIMIT:
            raise serializers.ValidationError(
                _(
                    "Component %(component)s is used by order option %(option)s; "
                    "change or remove that option first."
                )
                % {"component": self.instance.type, "option": option}
            )


class ExportImportOfferingComponentSerializer(OfferingComponentSerializer):
    offering_id = serializers.IntegerField(write_only=True, required=False)

    class Meta(OfferingComponentSerializer.Meta):
        fields = OfferingComponentSerializer.Meta.fields + ("offering_id",)

    def _validate_prepaid_billing_type(self, attrs, is_prepaid):
        # An export restores components as they were. Nested under the
        # offering or a plan component it is validated without an instance, so
        # a component kept from before one-time-only prepaid would read as new
        # and block re-importing the offering it came from.
        return


class ExportImportPlanComponentSerializer(serializers.ModelSerializer):
    component = ExportImportOfferingComponentSerializer(required=False)
    component_id = serializers.IntegerField(write_only=True, required=False)
    plan_id = serializers.IntegerField(write_only=True, required=False)

    class Meta:
        model = models.PlanComponent
        fields = (
            "amount",
            "price",
            "future_price",
            "component",
            "component_id",
            "plan_id",
        )


class UserAuthMethodCountSerializer(serializers.Serializer):
    method = serializers.CharField(help_text="Authentication method")
    count = serializers.IntegerField(help_text="Number of users")


class UserIdentitySourceCountSerializer(serializers.Serializer):
    identity_source = serializers.CharField(help_text="Identity source")
    count = serializers.IntegerField(help_text="Number of users")


class UserOrganizationCountSerializer(serializers.Serializer):
    organization = serializers.CharField(help_text="Organization name")
    count = serializers.IntegerField(help_text="Number of users")


class UserAffiliationCountSerializer(serializers.Serializer):
    affiliation = serializers.CharField(help_text="Affiliation name")
    count = serializers.IntegerField(help_text="Number of users")


class UserAffiliationDetailSerializer(serializers.Serializer):
    affiliation = serializers.CharField(help_text="Raw affiliation URN")
    organization = serializers.CharField(allow_null=True)
    country = serializers.CharField(allow_null=True, help_text="ISO country code")
    category = serializers.CharField()
    identifier = serializers.CharField(allow_null=True)
    count = serializers.IntegerField(help_text="Number of users")


class UserOrganizationTypeCountSerializer(serializers.Serializer):
    organization_type = serializers.CharField(
        help_text="Organization type (SCHAC URN)", allow_null=True
    )
    count = serializers.IntegerField(help_text="Number of users")


class UserJobTitleCountSerializer(serializers.Serializer):
    job_title = serializers.CharField(help_text="Job title", allow_null=True)
    count = serializers.IntegerField(help_text="Number of users")


class ExportImportPlanSerializer(serializers.ModelSerializer):
    """Serializer for export and import of plan from/to an exported offering.
    This serializer differs from PlanDetailsSerializer in methods and fields."""

    components = ExportImportPlanComponentSerializer(many=True)
    offering_id = serializers.IntegerField(write_only=True, required=False)

    class Meta:
        model = models.Plan
        fields = (
            "name",
            "description",
            "article_code",
            "max_amount",
            "archived",
            "billing_mode",
            "is_active",
            "unit_price",
            "unit",
            "init_price",
            "switch_price",
            "components",
            "offering_id",
        )

    def save(self, **kwargs):
        validated_data = self.validated_data
        components = validated_data.pop("components", [])
        plan = super().save(**kwargs)

        offering_components = []

        for component in components:
            serialized_offering_component = component.get("component")

            if serialized_offering_component:
                offering_component = plan.offering.components.get(
                    type=serialized_offering_component["type"]
                )
                offering_components.append(offering_component)

        plan.components.exclude(component__in=offering_components).delete()

        for component in components:
            component["plan_id"] = plan.id
            serialized_offering_component = component.pop("component")

            if serialized_offering_component:
                offering_component = plan.offering.components.get(
                    type=serialized_offering_component["type"]
                )
                component["component_id"] = offering_component.id
                offering_components.append(offering_component)

                if plan.components.filter(
                    component_id=component["component_id"]
                ).exists():
                    existed_component = plan.components.get(
                        component_id=component["component_id"]
                    )
                    component_serializer = ExportImportPlanComponentSerializer(
                        existed_component, data=component
                    )
                else:
                    component_serializer = ExportImportPlanComponentSerializer(
                        data=component
                    )
            else:
                component_serializer = ExportImportPlanComponentSerializer(
                    data=component
                )

            component_serializer.is_valid(raise_exception=True)
            component_serializer.save()

        return plan


class ExportImportOfferingSerializer(serializers.ModelSerializer):
    category_id = serializers.IntegerField(write_only=True, required=False)
    customer_id = serializers.IntegerField(write_only=True, required=False)
    components = ExportImportOfferingComponentSerializer(many=True)
    plans = ExportImportPlanSerializer(many=True)
    plugin_options = MergedPluginOptionsSerializer(required=False)
    secret_options = MergedSecretOptionsSerializer(required=False)

    class Meta:
        model = models.Offering
        fields = (
            "name",
            "description",
            "full_description",
            "access_url",
            "attributes",
            "options",
            "components",
            "plugin_options",
            "secret_options",
            "state",
            "vendor_details",
            "getting_started",
            "integration_guide",
            "type",
            "shared",
            "billable",
            "category_id",
            "customer_id",
            "plans",
            "latitude",
            "longitude",
        )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if self.instance:
            self._validate_display_limit_components(attrs.get("components", []))
        return attrs

    def _validate_display_limit_components(self, components):
        # The import replaces the components wholesale, past the guards on
        # removing or re-billing a component one at a time. Its payload has no
        # resource options, so the existing ones keep referring to them.
        billing_types = {
            component["type"]: component.get("billing_type") for component in components
        }
        for component_type, option in display_limits.display_limit_options(
            self.instance.resource_options
        ).items():
            if billing_types.get(component_type) != BillingTypes.USAGE:
                raise serializers.ValidationError(
                    {
                        "components": _(
                            "Component %(component)s is used by resource option "
                            "%(option)s; change or remove that option first."
                        )
                        % {"component": component_type, "option": option}
                    }
                )

    def save(self, **kwargs):
        validated_data = self.validated_data
        components = validated_data.pop("components", [])
        plans = validated_data.pop("plans", [])
        offering = super().save(**kwargs)

        component_types = []

        for component in components:
            component["offering_id"] = offering.id
            component_types.append(component["type"])

            if offering.components.filter(type=component["type"]).exists():
                existed_component = offering.components.get(type=component["type"])
                component_serializer = ExportImportOfferingComponentSerializer(
                    existed_component, data=component
                )
            else:
                component_serializer = ExportImportOfferingComponentSerializer(
                    data=component
                )

            component_serializer.is_valid(raise_exception=True)
            component_serializer.save()

        removed = offering.components.exclude(type__in=component_types)
        # Their agent configuration entries go with them, as when a component
        # is removed through the API; else the next save of it is refused.
        site_agent_configuration.follow_component_changes(
            offering,
            dict.fromkeys(removed.values_list("type", flat=True)),
        )
        removed.delete()

        plan_names = []

        for plan in plans:
            plan["offering_id"] = offering.id
            plan_names.append(plan["name"])

            if offering.plans.filter(name=plan["name"]).exists():
                existed_plan = offering.plans.get(name=plan["name"])
                plan_serializer = ExportImportPlanSerializer(existed_plan, data=plan)
            else:
                plan_serializer = ExportImportPlanSerializer(data=plan)

            plan_serializer.is_valid(raise_exception=True)
            plan_serializer.save()

        offering.plans.exclude(name__in=plan_names).delete()

        return offering


class PlanComponentSerializer(serializers.ModelSerializer):
    offering_uuid = serializers.ReadOnlyField(source="plan.offering.uuid")
    offering_name = serializers.ReadOnlyField(source="plan.offering.name")
    plan_uuid = serializers.ReadOnlyField(source="plan.uuid")
    plan_name = serializers.ReadOnlyField(source="plan.name")
    plan_unit = serializers.ReadOnlyField(source="plan.unit")
    component_name = serializers.ReadOnlyField(source="component.name")
    measured_unit = serializers.SerializerMethodField()
    billing_type = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_measured_unit(self, plan_component):
        if plan_component.component is None:
            return None
        return billing_mode.resolve_component(
            plan_component.component, plan_component.plan
        ).measured_unit

    @extend_schema_field(serializers.ChoiceField(choices=BillingTypes.CHOICES))
    def get_billing_type(self, plan_component):
        if plan_component.component is None:
            return None
        return billing_mode.resolve_component(
            plan_component.component, plan_component.plan
        ).billing_type

    class Meta:
        model = models.PlanComponent
        fields = (
            "offering_uuid",
            "offering_name",
            "plan_uuid",
            "plan_name",
            "plan_unit",
            "component_name",
            "measured_unit",
            "billing_type",
            "amount",
            "price",
            "future_price",
            "discount_formula",
            "discount_aggregation",
        )


class NestedEndpointSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.OfferingAccessEndpoint
        fields = ("uuid", "name", "url")

    url = serializers.CharField(
        max_length=200,
        validators=[core_validators.BackendURLValidator()],
        help_text="URL of the access endpoint",
    )


class EndpointUUIDSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(help_text="UUID of the access endpoint")


class UpdateEndpointSerializer(NestedEndpointSerializer):
    class Meta(NestedEndpointSerializer.Meta):
        extra_kwargs = {"name": {"required": False}}

    uuid = serializers.UUIDField(help_text="UUID of the access endpoint")
    url = serializers.CharField(
        required=False,
        max_length=200,
        validators=[core_validators.BackendURLValidator()],
        help_text="URL of the access endpoint",
    )


class NestedOfferingAccessSubnetSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.OfferingAccessSubnet
        fields = ("uuid", "inet", "description")

    inet = serializers.CharField()


class NestedSoftwareCatalogSerializer(serializers.ModelSerializer):
    catalog = CatalogSummarySerializer(read_only=True)
    partition = PartitionSummarySerializer(read_only=True, allow_null=True)
    package_count = serializers.SerializerMethodField()
    # Declared explicitly so the schema renders an array; a bare JSONField is
    # mapped to a free-form object by JSONFieldExtension.
    enabled_cpu_family = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_("List of enabled CPU families: ['x86_64', 'aarch64']"),
    )
    enabled_cpu_microarchitectures = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_("List of enabled CPU microarchitectures: ['generic', 'zen3']"),
    )

    class Meta:
        model = models.OfferingSoftwareCatalog
        fields = (
            "uuid",
            "catalog",
            "enabled_cpu_family",
            "enabled_cpu_microarchitectures",
            "package_count",
            "partition",
        )

    @extend_schema_field(serializers.IntegerField())
    def get_package_count(self, obj):
        """Get total number of packages in this catalog."""
        return obj.catalog.packages.count()


class OfferingBackendMetadataSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Offering
        fields = ("backend_metadata",)


@extend_schema_field(OfferingOptionsSerializer)
class OfferingOptionsField(serializers.JSONField):
    pass


class BillingModeComponentSerializer(serializers.Serializer):
    """An offering component as a plan in one billing mode would bill it."""

    type = serializers.CharField()
    billing_type = serializers.ChoiceField(choices=BillingTypes.CHOICES)
    measured_unit = serializers.CharField(allow_blank=True)
    is_prepaid = serializers.BooleanField()
    limit_period = serializers.ChoiceField(choices=LimitPeriods.CHOICES)


class OfferingComplianceChecklistSerializer(serializers.ModelSerializer):
    """The checklist assigned to an offering, readable by those who manage it.

    ``compliance_checklist`` links to the staff-only admin endpoint, so the
    offering's own managers could not resolve it.
    """

    questions_count = serializers.IntegerField(source="questions.count", read_only=True)

    class Meta:
        model = checklist_models.Checklist
        fields = ("uuid", "name", "description", "questions_count")
        read_only_fields = fields


class ProviderOfferingDetailsSerializer(
    core_serializers.SlugSerializerMixin,
    core_serializers.RestrictedSerializerMixin,
    structure_serializers.CountrySerializerMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    attributes = serializers.JSONField(required=False)
    options = OfferingOptionsField(read_only=True)
    resource_options = OfferingOptionsField(read_only=True)
    plugin_options = MergedPluginOptionsField(read_only=True)
    account_settings = serializers.SerializerMethodField()
    secret_options = MergedSecretOptionsField(read_only=True)
    agent_configuration = site_agent_configuration.AgentConfigurationSerializer(
        read_only=True
    )
    service_attributes = serializers.SerializerMethodField()
    # What the caller may change on the offering-update page. The provider-only
    # fields above are dropped for anyone who fails the first of these, so a
    # client cannot tell "no permission" from "nothing configured" without them.
    can_update_integration = serializers.SerializerMethodField()
    can_update_options = serializers.SerializerMethodField()
    components = OfferingComponentSerializer(required=False, many=True)
    limit_precision_advisory = serializers.SerializerMethodField()
    order_count = serializers.SerializerMethodField()
    billing_period_applies = serializers.SerializerMethodField()
    billing_mode_components = serializers.SerializerMethodField()
    plans = BaseProviderPlanSerializer(many=True, required=False)
    screenshots = NestedScreenshotSerializer(many=True, read_only=True)
    state = serializers.SerializerMethodField()
    scope = core_serializers.GenericRelatedField(read_only=True)
    scope_uuid = serializers.UUIDField(
        read_only=True, source="scope.uuid", allow_null=True
    )
    scope_name = serializers.CharField(
        read_only=True, source="scope.name", allow_null=True
    )
    scope_state = serializers.SerializerMethodField()
    scope_error_message = serializers.SerializerMethodField()
    scope_resource = serializers.SerializerMethodField()
    scope_resource_uuid = serializers.SerializerMethodField()
    scope_resource_name = serializers.SerializerMethodField()
    files = NestedOfferingFileSerializer(many=True, read_only=True)
    quotas = serializers.SerializerMethodField()
    organization_groups = structure_serializers.OrganizationGroupSerializer(
        many=True, read_only=True
    )
    tags = NestedTagSerializer(many=True, read_only=True)
    total_customers = serializers.SerializerMethodField()
    total_cost = serializers.SerializerMethodField()
    total_cost_estimated = serializers.SerializerMethodField()
    endpoints = NestedEndpointSerializer(many=True, read_only=True)
    default_access_subnets = NestedOfferingAccessSubnetSerializer(
        many=True, read_only=True
    )
    software_catalogs = NestedSoftwareCatalogSerializer(many=True, read_only=True)
    partitions = NestedPartitionSerializer(many=True, read_only=True)
    qos_profiles = NestedQoSSerializer(many=True, read_only=True)
    has_compliance_requirements = serializers.SerializerMethodField()
    billing_type_classification = serializers.SerializerMethodField()
    effective_available_limits = serializers.SerializerMethodField()
    compliance_checklist = serializers.HyperlinkedRelatedField(
        queryset=checklist_models.Checklist.objects.filter(
            checklist_type=checklist_enums.ChecklistTypes.OFFERING_COMPLIANCE
        ),
        view_name="checklists-admin-detail",
        lookup_field="uuid",
        required=False,
        allow_null=True,
    )
    compliance_checklist_details = OfferingComplianceChecklistSerializer(
        source="compliance_checklist", read_only=True, allow_null=True
    )
    # `profile` (FK to OfferingProfile) is intentionally NOT exposed for
    # write here. Binding an offering to a service profile is a staff-only
    # operation handled through the dedicated ``set_profile`` action on
    # ``ProviderOfferingViewSet``. Only the read-only display fields below
    # are exposed.
    profile_uuid = serializers.UUIDField(
        read_only=True, source="profile.uuid", allow_null=True
    )
    profile_name = serializers.CharField(
        read_only=True, source="profile.name", allow_null=True
    )
    offering_group = serializers.HyperlinkedRelatedField(
        view_name="marketplace-offering-group-detail",
        lookup_field="uuid",
        read_only=True,
        allow_null=True,
    )
    template_uuid = serializers.UUIDField(
        source="template.uuid", read_only=True, allow_null=True
    )
    template_name = serializers.CharField(
        source="template.name", read_only=True, allow_null=True
    )

    class Meta:
        model = models.Offering
        fields = (
            "url",
            "uuid",
            "created",
            "billing_period_applies",
            "billing_mode_components",
            "name",
            "slug",
            "description",
            "full_description",
            "privacy_policy_link",
            "helpdesk_url",
            "documentation_url",
            "access_url",
            "endpoints",
            "default_access_subnets",
            "software_catalogs",
            "partitions",
            "qos_profiles",
            "customer",
            "customer_uuid",
            "customer_name",
            "project",
            "project_uuid",
            "project_name",
            "category",
            "category_uuid",
            "category_title",
            "attributes",
            "options",
            "resource_options",
            "components",
            "limit_precision_advisory",
            "plugin_options",
            "account_settings",
            "secret_options",
            "agent_configuration",
            "service_attributes",
            "can_update_integration",
            "can_update_options",
            "state",
            "vendor_details",
            "getting_started",
            "integration_guide",
            "thumbnail",
            "order_count",
            "plans",
            "screenshots",
            "type",
            "shared",
            "billable",
            "scope",
            "scope_uuid",
            "scope_name",
            "scope_state",
            "scope_error_message",
            "scope_resource",
            "scope_resource_uuid",
            "scope_resource_name",
            "files",
            "quotas",
            "paused_reason",
            "datacite_doi",
            "citation_count",
            "latitude",
            "longitude",
            "country",
            "backend_id",
            "backend_id_rules",
            "organization_groups",
            "tags",
            "image",
            "total_customers",
            "total_cost",
            "total_cost_estimated",
            "parent_description",
            "parent_uuid",
            "parent_name",
            "backend_metadata",
            "has_compliance_requirements",
            "billing_type_classification",
            "effective_available_limits",
            "compliance_checklist",
            "compliance_checklist_details",
            "profile_uuid",
            "profile_name",
            "offering_group",
            "offering_group_uuid",
            "offering_group_title",
            "template_uuid",
            "template_name",
            "template_version",
        )
        related_paths = {
            "customer": ("uuid", "name"),
            "project": ("uuid", "name"),
            "category": ("uuid", "title"),
            "parent": (
                "uuid",
                "description",
                "name",
            ),
            "offering_group": ("uuid", "title"),
        }
        protected_fields = ("customer", "type")
        read_only_fields = (
            "state",
            "paused_reason",
            "citation_count",
            "project",
            "template_version",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
            },
            "customer": {
                "lookup_field": "uuid",
                "view_name": "customer-detail",
                "allow_null": True,
            },
            "customer_name": {"allow_null": True},
            "customer_uuid": {"allow_null": True},
            "project": {
                "lookup_field": "uuid",
                "view_name": "project-detail",
                "allow_null": True,
            },
            "project_name": {"allow_null": True},
            "project_uuid": {"allow_null": True},
            "parent_name": {"allow_null": True},
            "parent_uuid": {"allow_null": True},
            "parent_description": {"allow_null": True},
            "category": {
                "lookup_field": "uuid",
                "view_name": "marketplace-category-detail",
            },
            "offering_group_uuid": {"allow_null": True},
            "offering_group_title": {"allow_null": True},
        }
        view_name = "marketplace-provider-offering-detail"

    def get_fields(self):
        fields = super().get_fields()
        method = self.context["view"].request.method
        if method == "GET":
            if "components" in fields:
                fields["components"] = serializers.SerializerMethodField(
                    "get_components"
                )
            if "plans" in fields:
                fields["plans"] = serializers.SerializerMethodField(
                    "get_filtered_plans"
                )
            if "attributes" in fields:
                fields["attributes"] = serializers.SerializerMethodField(
                    "get_attributes"
                )
            if (
                "plugin_options" in fields
                and isinstance(self.instance, models.Offering)
                and self.instance.parent
            ):
                fields["plugin_options"] = MergedPluginOptionsField(
                    source="parent.plugin_options", read_only=True
                )

        return fields

    @extend_schema_field(OfferingAccountSettingsSerializer)
    def get_account_settings(self, offering: models.Offering):
        return offering.account_settings

    #: Rendered only for a caller entitled to this particular offering.
    PROVIDER_ONLY_FIELDS = (
        "secret_options",
        "service_attributes",
        "agent_configuration",
    )

    def _check_offering_access(self, gate, offering=None) -> bool:
        """Whether the caller passes one provider-side gate for one offering.

        Decided per offering rather than per serializer: a page is rendered by a
        single child serializer, so a decision taken once would apply whichever
        offering sorted first to every other row.
        """
        request = self.context.get("request")
        if not request:
            return False
        offering = offering if offering is not None else self.instance
        if not offering:
            return False
        # Each gate costs a query per source path, and a serializer may render
        # the same offering more than once, so remember the verdict. The context
        # is shared by every child of a list serializer, and keyed by gate as
        # well as offering since the two gates answer independently.
        memo = self.context.setdefault("_provider_field_access", {})
        key = (gate.__name__, getattr(offering, "pk", None))
        if key[1] is None:
            return bool(gate(request, offering))
        if key not in memo:
            memo[key] = bool(gate(request, offering))
        return memo[key]

    def can_see_secret_options(self, offering=None) -> bool:
        """Whether the caller may see the provider-only fields of one offering."""
        return self._check_offering_access(permissions.can_see_secret_options, offering)

    def get_can_update_integration(self, offering: models.Offering) -> bool:
        return self.can_see_secret_options(offering)

    def get_can_update_options(self, offering: models.Offering) -> bool:
        return self._check_offering_access(
            permissions.can_update_offering_options, offering
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if any(field in data for field in self.PROVIDER_ONLY_FIELDS):
            if not self.can_see_secret_options(instance):
                for field in self.PROVIDER_ONLY_FIELDS:
                    data.pop(field, None)
        return data

    def get_total_customers(self, offering: models.Offering) -> int | None:
        # Added via annotate in ProviderOfferingViewSet.get_queryset
        try:
            return offering.total_customers
        except AttributeError:
            return None

    def get_total_cost(self, offering: models.Offering) -> int | None:
        # Added via annotate in ProviderOfferingViewSet.get_queryset
        try:
            return offering.total_cost
        except AttributeError:
            return None

    def get_total_cost_estimated(self, offering: models.Offering) -> int | None:
        # Added via annotate in ProviderOfferingViewSet.get_queryset
        try:
            return offering.total_cost_estimated
        except AttributeError:
            return None

    def get_state(
        self, offering: models.Offering
    ) -> Literal["Draft", "Active", "Paused", "Archived", "Unavailable"]:
        return offering.get_state_display()

    @extend_schema_field(
        serializers.ChoiceField(choices=CoreStates.labels, allow_null=True)
    )
    def get_scope_state(self, offering: models.Offering):
        try:
            return offering.scope.get_state_display()
        except AttributeError:
            return None

    def get_scope_error_message(self, offering: models.Offering) -> str | None:
        try:
            return offering.scope.error_message
        except AttributeError:
            return None

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_scope_resource(self, offering: models.Offering):
        # The URL is built from the annotated UUID, so that resolving it does
        # not cost an extra query. See get_scope_resource_uuid.
        uuid = getattr(offering, "scope_resource_uuid", None)
        request = self.context.get("request")
        if not uuid or request is None:
            return None
        return reverse(
            "marketplace-resource-detail",
            kwargs={"uuid": uuid.hex},
            request=request,
        )

    def get_scope_resource_uuid(self, offering: models.Offering) -> str | None:
        # Added via annotate in offering viewsets, in detail view only,
        # because the lookup is not worth an extra join in the list view.
        try:
            return offering.scope_resource_uuid.hex
        except AttributeError:
            return None

    def get_scope_resource_name(self, offering: models.Offering) -> str | None:
        # See get_scope_resource_uuid.
        return getattr(offering, "scope_resource_name", None)

    @extend_schema_field(QuotaSerializer(many=True))
    def get_quotas(self, offering: models.Offering):
        try:
            return offering.scope.quotas
        except AttributeError:
            return []

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_limit_precision_advisory(self, offering: models.Offering) -> str | None:
        """What to tell the provider before they raise a component's precision.

        Plugins that know their backend cannot hold a fraction refuse it
        outright through ``max_limit_decimal_places``. This is for the one that
        cannot know: the site agent fronts many backends, so the answer belongs
        to the individual offering rather than to the type, and it advises
        rather than refuses. Null when there is nothing to say.

        Answered only for a single offering, or when a list request names the
        field -- the same rule ProviderOfferingViewSet applies to its expensive
        annotations, and for the same reason: the plugin answers it with a
        query, so on a list it would cost one per row. A list of offerings
        carries no precision field to advise about, and the component editor
        reads the offering one at a time.
        """
        view = self.context.get("view")
        if view is not None and not getattr(view, "detail", False):
            request = getattr(view, "request", None)
            asked_for = request is not None and "limit_precision_advisory" in (
                request.query_params.getlist("field")
            )
            if not asked_for:
                return None
        advisory = plugins.manager.get_limit_precision_advisory(offering)
        return str(advisory) if advisory else None

    def get_order_count(self, offering: models.Offering) -> int:
        try:
            return offering.get_quota_usage("order_count")
        except ObjectDoesNotExist:
            return 0

    @extend_schema_field(
        {
            "type": "object",
            "additionalProperties": {"type": "boolean"},
            "description": (
                "Per plan billing mode, whether a plan's billing period changes "
                "what is invoiced. False means every component of this offering "
                "would price a quantity of its own under that mode, so the "
                "period is inert on the invoice."
            ),
        }
    )
    def get_billing_period_applies(self, offering: models.Offering) -> dict:
        """Whether the plan's billing period matters, per billing mode.

        The plan form needs this before a plan exists, so it cannot be derived
        from a plan's resolved components; answering it here keeps the rule in
        the resolver rather than duplicated in the client.
        """
        return {
            mode: billing_mode.billing_period_applies(offering, mode)
            for mode, _label in BillingModes.CHOICES
        }

    @extend_schema_field(
        serializers.DictField(
            child=serializers.ListField(child=BillingModeComponentSerializer()),
            help_text=(
                "Per plan billing mode, every component of this offering as a "
                "plan in that mode would bill it: billing type, measured unit, "
                "prepaid flag and limit period."
            ),
        )
    )
    def get_billing_mode_components(self, offering: models.Offering) -> dict:
        """How each component would bill under each plan mode.

        A plan exposes its own resolved components, but the plan form has to
        price a mode before any plan carries it -- the first usage plan on an
        offering bills core-hours, not the cores the offering stores. Only the
        resolver knows those units, so it answers here rather than in a copy
        of the rule in the client.
        """
        return {
            mode: [
                {
                    "type": effective.type,
                    "billing_type": effective.billing_type,
                    "measured_unit": effective.measured_unit,
                    "is_prepaid": effective.is_prepaid,
                    "limit_period": effective.limit_period,
                }
                for effective in billing_mode.ResolvedPlan(
                    offering, billing_mode.PlanModeStub(mode)
                ).components.values()
            ]
            for mode, _label in BillingModes.CHOICES
        }

    @extend_schema_field(OfferingComponentSerializer(many=True))
    def get_components(self, offering: models.Offering):
        qs = (offering.parent or offering).components
        func = manager.get_components_filter(offering.type)
        if func:
            qs = func(offering, qs)
        return OfferingComponentSerializer(qs, many=True, context=self.context).data

    @extend_schema_field(BaseProviderPlanSerializer(many=True))
    def get_filtered_plans(self, offering: models.Offering):
        customer_uuid = self.context["request"].GET.get("allowed_customer_uuid")
        user = self.context["request"].user
        qs = catalog_utils.get_plans_available_for_user(
            user=user, offering=offering, allowed_customer_uuid=customer_uuid
        )
        return BaseProviderPlanSerializer(qs, many=True, context=self.context).data

    @extend_schema_field(dict)
    def get_attributes(self, offering: models.Offering) -> dict[str, any]:
        func = manager.get_change_attributes_for_view(offering.type)

        if func:
            return func(offering.attributes)

        return offering.attributes

    @extend_schema_field(dict)
    def get_service_attributes(self, offering: models.Offering) -> dict[str, any]:
        # Resolving offering.scope costs a query per row, and to_representation
        # drops the key for a caller who may not see it — so do not pay for it.
        if not self.can_see_secret_options(offering):
            return {}
        try:
            service = offering.scope
        except AttributeError:
            return {}
        # Only an offering's own settings are its to show. A per-tenant offering
        # is scoped to the tenant, whose service settings are the provider's
        # admin credentials: the gate above passes for the consumer who owns
        # the offering, not for the organization that owns those settings.
        if not isinstance(service, structure_models.ServiceSettings):
            return {}
        return {
            "backend_url": service.backend_url,
            "username": service.username,
            "password": service.password,
            "domain": service.domain,
            "token": service.token,
            **service.options,
        }

    @extend_schema_field(serializers.BooleanField())
    def get_has_compliance_requirements(self, offering: models.Offering) -> bool:
        """Quick check if this offering requires compliance."""
        return offering.compliance_checklist is not None

    def get_billing_type_classification(self, offering: models.Offering) -> str:
        """
        Classify offering components by billing type.
        Returns 'limit_only', 'usage_only', or 'mixed'.
        """
        components = offering.components.all()
        if not components.exists():
            return "mixed"

        billing_types = set(component.billing_type for component in components)
        # Plans may override the builtin components; count those modes too.
        if billing_mode.offering_has_builtin_components(offering):
            plan_modes = set(offering.plans.values_list("billing_mode", flat=True))
            if BillingModes.USAGE in plan_modes:
                billing_types.add(BillingTypes.USAGE)
            if BillingModes.LIMIT in plan_modes:
                billing_types.add(BillingTypes.LIMIT)

        if billing_types == {BillingTypes.LIMIT}:
            return "limit_only"
        elif billing_types == {BillingTypes.USAGE}:
            return "usage_only"
        else:
            return "mixed"

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_effective_available_limits(self, offering: models.Offering) -> list[str]:
        """
        Returns the union of plugin-registered available limits and
        custom LIMIT-type components added by the service provider.
        """
        plugin_limits = plugins.manager.get_available_limits(offering.type)
        builtin_types = {c.type for c in plugins.manager.get_components(offering.type)}
        custom_limit_types = list(
            offering.components.filter(billing_type=BillingTypes.LIMIT)
            .exclude(type__in=builtin_types)
            .values_list("type", flat=True)
        )
        return list(set(plugin_limits + custom_limit_types))


# The provider organization's fields every signed-in user who can see its
# offerings sees once the provider sets show_supplier_details. Fax numbers,
# departments and other lines a finance system asks for go in contact_details.
SUPPLIER_DETAILS_FIELDS = (
    "name",
    "address",
    "street",
    "house_nr",
    "city",
    "postal",
    "country",
    "phone_number",
    "email",
    "vat_code",
    "registration_code",
    "contact_details",
)


class SupplierDetailsSerializer(serializers.Serializer):
    """The provider organization's details, with only the fields that are set."""

    name = serializers.CharField(required=False)
    address = serializers.CharField(required=False)
    street = serializers.CharField(required=False)
    house_nr = serializers.CharField(required=False)
    city = serializers.CharField(required=False)
    postal = serializers.CharField(required=False)
    country = serializers.CharField(required=False)
    phone_number = serializers.CharField(required=False)
    email = serializers.EmailField(required=False)
    vat_code = serializers.CharField(required=False, help_text="VAT number")
    registration_code = serializers.CharField(
        required=False, help_text="Company registration number"
    )
    contact_details = serializers.CharField(required=False)


def build_supplier_details(offering: models.Offering) -> dict | None:
    """The provider's details for a signed-in user, or None unless it opted in."""
    customer = offering.customer
    if customer is None:
        return None
    try:
        service_provider = customer.serviceprovider
    except models.ServiceProvider.DoesNotExist:
        return None
    if not service_provider.show_supplier_details:
        return None
    details = {}
    for field in SUPPLIER_DETAILS_FIELDS:
        value = getattr(customer, field, None)
        if value:
            details[field] = str(value)
    return details


class PublicOfferingDetailsSerializer(ProviderOfferingDetailsSerializer):
    # Which offering template the provider started from is the provider's own.
    template_uuid = None
    template_name = None

    class Meta(ProviderOfferingDetailsSerializer.Meta):
        view_name = "marketplace-public-offering-detail"
        # limit_precision_advisory names the provider's own backend and exists
        # for the component editor. A consumer browsing the marketplace has
        # nothing to configure with it and no business knowing the provider
        # runs SLURM. Nor the offering template it was created from.
        fields = tuple(
            f
            for f in ProviderOfferingDetailsSerializer.Meta.fields
            if f
            not in (
                "backend_id_rules",
                "limit_precision_advisory",
                "template_uuid",
                "template_name",
                "template_version",
            )
        ) + (
            "user_has_consent",
            "user_has_offering_user",
            "is_accessible",
            "open_for_proposals",
            "supplier_details",
        )

    plugin_options = MergedPluginOptionsField(read_only=True)
    supplier_details = serializers.SerializerMethodField(
        help_text=(
            "The provider organization's contact details (name, address, phone, "
            "email, VAT and registration numbers, contact details), with only the "
            "fields that are set. The service provider chooses to show them to "
            "every signed-in user who can see its offerings; null when it does "
            "not, and for anonymous visitors."
        )
    )
    user_has_consent = serializers.SerializerMethodField()
    user_has_offering_user = serializers.SerializerMethodField()
    is_accessible = serializers.SerializerMethodField()
    open_for_proposals = serializers.SerializerMethodField()

    @extend_schema_field(QuotaSerializer(many=True))
    def get_quotas(self, offering: models.Offering):
        """Quotas of a child offering describe the customer's own tenant.

        A top-level offering is scoped to the provider's service settings, so its
        totals are the provider's capacity and stay out of the public payload.
        """
        if offering.parent_id is None:
            return []
        return super().get_quotas(offering)

    @extend_schema_field(BasePublicPlanSerializer(many=True))
    def get_filtered_plans(self, offering: models.Offering):
        customer_uuid = self.context["request"].GET.get("allowed_customer_uuid")
        user = self.context["request"].user
        qs = catalog_utils.get_plans_available_for_user(
            user=user, offering=offering, allowed_customer_uuid=customer_uuid
        )
        return BasePublicPlanSerializer(qs, many=True, context=self.context).data

    @extend_schema_field(SupplierDetailsSerializer(allow_null=True))
    def get_supplier_details(self, offering: models.Offering) -> dict | None:
        # For consumers, not for anonymous visitors of a public marketplace.
        request = self.context.get("request")
        if not request or not request.user or request.user.is_anonymous:
            return None
        return build_supplier_details(offering)

    @extend_schema_field(serializers.BooleanField())
    def get_user_has_consent(self, offering: models.Offering) -> bool:
        """Check if the current user has active consent for this offering."""
        request = self.context.get("request")
        if not request or not request.user or request.user.is_anonymous:
            return False

        return models.UserOfferingConsent.objects.filter(
            user=request.user, offering=offering, revocation_date__isnull=True
        ).exists()

    @extend_schema_field(serializers.BooleanField())
    def get_user_has_offering_user(self, offering: models.Offering) -> bool:
        """Check if the current user has an OfferingUser record for this offering."""
        request = self.context.get("request")
        if not request or not request.user or request.user.is_anonymous:
            return False

        return models.OfferingUser.objects.filter(
            user=request.user, offering=offering
        ).exists()

    @extend_schema_field(serializers.BooleanField())
    def get_is_accessible(self, offering: models.Offering) -> bool:
        """Returns True if current user can order this offering."""
        request = self.context.get("request")
        if not request or not request.user or request.user.is_anonymous:
            return False
        if request.user.is_staff or request.user.is_support:
            return True
        if permissions.offering_is_restricted(offering):
            held = getattr(request, "_restricted_role_names", None)
            if held is None:
                held = permissions.user_active_role_names(request.user)
                request._restricted_role_names = held
            if not permissions.user_holds_restricted_role_anywhere(
                request.user, offering, held_role_names=held
            ):
                return False
        # Check if user has accessible plans for this offering
        plans = catalog_utils.get_plans_available_for_user(request.user, offering)
        return plans.filter(archived=False).exists()

    @extend_schema_field(serializers.BooleanField())
    def get_open_for_proposals(self, offering: models.Offering) -> bool:
        """Offering can be requested via a proposal in an active call with an open or upcoming round.

        Says nothing about *this* user's eligibility for those calls — the call's
        own restrictions are checked by the public call eligibility endpoint.
        The fallback below covers serialization outside an annotated queryset.
        """
        annotated = getattr(offering, "open_for_proposals", None)
        if annotated is not None:
            return annotated
        return hooks.is_offering_open_for_proposals(offering)

    def get_fields(self):
        fields = super().get_fields()
        fields.pop("secret_options", None)
        fields.pop("service_attributes", None)
        fields.pop("agent_configuration", None)
        return fields


class OfferingComponentLimitSerializer(serializers.Serializer):
    min = serializers.IntegerField(min_value=0, help_text="Minimum allowed value")
    max = serializers.IntegerField(min_value=0, help_text="Maximum allowed value")
    max_available_limit = serializers.IntegerField(
        min_value=0, help_text="Maximum available limit across all resources"
    )


def validate_plan_billing_mode(offering, mode, plan=None):
    """A plan mode other than inherit needs builtin components to act on,
    and it is frozen while resources use the plan."""
    error = billing_mode.check_plan_billing_mode(offering, mode, plan)
    if error:
        raise serializers.ValidationError({"billing_mode": _(error)})


def create_plan(offering, plan_data):
    validate_plan_billing_mode(offering, plan_data.get("billing_mode"))
    components = {component.type: component for component in offering.components.all()}

    plan = models.Plan.objects.create(offering=offering, **plan_data)

    for name, component in components.items():
        models.PlanComponent.objects.create(
            plan=plan,
            component=component,
        )
    return plan


# Who OfferingCreateSerializer.validate lets create an offering. Change the two
# together.
OFFERING_CREATE_ACCESS = access.custom(
    f"Staff, or who holds {PermissionEnum.CREATE_OFFERING.value} on the "
    "organization named in the request."
)


class OfferingCreateSerializer(ProviderOfferingDetailsSerializer):
    class Meta(ProviderOfferingDetailsSerializer.Meta):
        model = models.Offering
        fields = ProviderOfferingDetailsSerializer.Meta.fields + ("limits",)

    limits = serializers.DictField(
        child=OfferingComponentLimitSerializer(), write_only=True, required=False
    )
    options = OfferingOptionsSerializer(required=False)
    resource_options = OfferingOptionsSerializer(required=False, for_resource=True)
    plugin_options = MergedPluginOptionsSerializer(required=False)
    agent_configuration = site_agent_configuration.AgentConfigurationSerializer(
        required=False
    )
    # full_description and vendor_details are TextField-backed, hence unbounded.
    description = core_serializers.HTMLCleanField(
        required=False, allow_blank=True, max_length=DESCRIPTION_LENGTH
    )
    full_description = core_serializers.HTMLCleanField(required=False, allow_blank=True)
    vendor_details = core_serializers.HTMLCleanField(required=False, allow_blank=True)
    offering_group = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.OfferingGroup.objects.all(),
        required=False,
        allow_null=True,
    )

    def to_internal_value(self, data):
        if isinstance(data, dict) and isinstance(data.get("type"), str):
            refuse_agent_configuration_of_other_types(
                normalize_offering_type(data["type"]), data.get("agent_configuration")
            )
        return super().to_internal_value(data)

    def validate(self, attrs):
        if not self.instance:
            if not has_permission(
                self.context["request"],
                PermissionEnum.CREATE_OFFERING,
                attrs["customer"],
            ):
                raise PermissionDenied()

        self._validate_customer(attrs)
        self._validate_offering_group(attrs)
        self._validate_attributes(attrs)
        self._validate_plans(attrs)
        self._validate_derived_options(attrs)
        self._validate_k8s_sites(attrs)

        validate_staff_only_plugin_options(
            self.context["request"], self.instance, attrs.get("plugin_options", {})
        )
        validate_uses_robot_accounts(self.instance, attrs.get("plugin_options", {}))
        validate_api_key_options(self.instance, attrs.get("plugin_options", {}))
        if "agent_configuration" in attrs:
            validate_agent_configuration_scope(
                attrs.get("type", getattr(self.instance, "type", None)),
                attrs["agent_configuration"],
                [component["type"] for component in attrs.get("components") or []],
            )
            if not self.instance:
                validate_agent_configuration_trust(
                    self.context["request"],
                    None,
                    attrs["customer"],
                    {},
                    attrs["agent_configuration"],
                )

        attrs.setdefault("options", {"options": {}, "order": []})
        attrs.setdefault("resource_options", {"options": {}, "order": []})

        return attrs

    def _validate_derived_options(self, attrs):
        options = (attrs.get("options") or {}).get("options")
        if options:
            offering_type = attrs.get("type", getattr(self.instance, "type", None))
            limit_types = {
                component.type
                for component in plugins.manager.get_components(offering_type)
                if component.billing_type == BillingTypes.LIMIT
            }
            limit_types |= {
                component["type"]
                for component in attrs.get("components") or []
                if component.get("billing_type") == BillingTypes.LIMIT
            }
            derived_limits.validate_derived_components(options, limit_types)
        if attrs.get("resource_options"):
            attrs["resource_options"] = k8s_egress.pair_resource_options(
                derived_limits.pair_resource_options(
                    attrs["resource_options"], options
                ),
                options,
            )
            network_options.validate_option_references(
                attrs["resource_options"].get("options"),
                options,
                field="resource_options",
            )
            self._validate_display_limits(attrs)

    def _validate_display_limits(self, attrs):
        offering_type = attrs.get("type", getattr(self.instance, "type", None))
        usage_types = {
            component.type
            for component in plugins.manager.get_components(offering_type)
            if component.billing_type == BillingTypes.USAGE
        }
        usage_types |= {
            component["type"]
            for component in attrs.get("components") or []
            if component.get("billing_type") == BillingTypes.USAGE
        }
        capped_types = {
            component["type"]
            for component in attrs.get("components") or []
            if component.get("spending_limit_periods")
        }
        display_limits.validate_components(
            attrs["resource_options"], usage_types, capped_types
        )

    def _validate_offering_group(self, attrs):
        offering_group = attrs.get("offering_group")
        if offering_group is None:
            return
        customer = attrs.get("customer") or (
            self.instance.customer if self.instance else None
        )
        if customer is not None and offering_group.customer_id != customer.id:
            raise serializers.ValidationError(
                {
                    "offering_group": _(
                        "Offering group must belong to the same customer as the offering."
                    )
                }
            )

    def validate_type(self, offering_type):
        # Store the canonical name even when a legacy alias is submitted.
        offering_type = normalize_offering_type(offering_type)
        # Validate against registered and enabled offering types
        if offering_type not in plugins.manager.get_offering_types():
            raise rf_exceptions.ValidationError(_("Invalid value."))
        return offering_type

    def _validate_attributes(self, attrs):
        category = attrs.get("category")
        if category is None and self.instance:
            category = self.instance.category

        attributes = attrs.get("attributes")
        if attributes is not None and not isinstance(attributes, dict):
            raise rf_exceptions.ValidationError(
                {"attributes": _("Dictionary is expected.")}
            )

        if attributes is None and self.instance:
            return

        if attributes is None:
            attributes = dict()

        validate_attributes(attributes, category)

    def _validate_customer(self, attrs):
        customer = attrs.get("customer")

        service_provider = models.ServiceProvider.objects.filter(
            customer=customer
        ).first()

        if service_provider is None:
            raise serializers.ValidationError(
                {"customer": _("Customer should be a service provider.")}
            )

    def validate_options(self, options):
        serializer = OfferingOptionsSerializer(data=options)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def _validate_k8s_sites(self, attrs):
        customer = attrs.get("customer") or getattr(self.instance, "customer", None)
        for key in ("options", "resource_options"):
            if attrs.get(key) is None:
                continue
            try:
                k8s_sites.check_offering_sites(attrs[key], customer)
            except serializers.ValidationError as e:
                raise serializers.ValidationError({key: e.detail})

    def _validate_plans(self, attrs):
        custom_components = attrs.get("components")
        if not custom_components and self.instance:
            custom_components = self.instance.components.all().values()

        offering_type = attrs.get("type", getattr(self.instance, "type", None))
        builtin_components = plugins.manager.get_components(offering_type)

        if builtin_components and attrs.get("components"):
            if {c.get("type") for c in attrs.get("components")} - {
                c.type for c in builtin_components
            }:
                raise serializers.ValidationError(
                    {"components": _("Extra components are not allowed.")}
                )

    def _create_plans(self, offering, plans):
        for plan_data in plans:
            create_plan(offering, plan_data)

    def _update_limits(self, offering, limits):
        for key, values in limits.items():
            min_value = values.get("min_value") or values.get("min")
            max_value = values.get("max_value") or values.get("max")
            max_available_limit = values.get("max_available_limit")

            limit_decimal_places = values.get("limit_decimal_places", 0)
            # A component whose type matches a plugin fixed component is routed
            # here rather than through create_offering_component, so without
            # this the precision a provider asked for was dropped in silence.
            utils.validate_component_precision_is_supported(
                offering.type, limit_decimal_places
            )

            models.OfferingComponent.objects.filter(offering=offering, type=key).update(
                min_value=min_value,
                max_value=max_value,
                max_available_limit=max_available_limit,
                limit_decimal_places=limit_decimal_places,
                article_code=values.get("article_code", ""),
            )

    def validate_plans(self, plans):
        if len(plans) < 1:
            raise serializers.ValidationError(
                {"plans": _("At least one plan should be specified.")}
            )
        return plans

    @transaction.atomic
    def create(self, validated_data):
        plans = validated_data.pop("plans", [])

        limits = validated_data.pop("limits", {})

        if not limits:
            custom_components = []
            limits = {}

            for component in validated_data.pop("components", []):
                if component["type"] in [
                    c.type
                    for c in plugins.manager.get_components(validated_data["type"])
                ]:
                    limits[component["type"]] = component
                else:
                    custom_components.append(component)
        else:
            custom_components = validated_data.pop("components", [])

        agent_configuration = validated_data.pop("agent_configuration", None)
        plugin_options = validated_data.get("plugin_options")
        if plugin_options and "grace_period_days" in plugin_options:
            # The new key replaces the legacy flag; null means inherit.
            plugin_options.pop("disable_grace_period", None)
            if plugin_options["grace_period_days"] is None:
                plugin_options.pop("grace_period_days")
        offering = super().create(validated_data)
        if agent_configuration is not None:
            offering.agent_configuration = agent_configuration
            offering.save(update_fields=["agent_configuration"])
            if agent_configuration:
                site_agent_configuration.record_change(
                    offering, self.context["request"].user
                )
        catalog_utils.create_offering_components(offering, custom_components)
        if limits:
            self._update_limits(offering, limits)
        self._create_plans(offering, plans)

        return offering


class OfferingPauseSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Offering
        fields = ["paused_reason"]


class PlanUpdateSerializer(BaseProviderPlanSerializer):
    class Meta(BaseProviderPlanSerializer.Meta):
        extra_kwargs = {
            "uuid": {"read_only": False},
        }


def validate_plan_unit_in_use(plan, attrs):
    """Refuse a new unit for a plan that resources use.

    Resources on the plan are billed by its unit, so it stays as it is while
    they exist; validate_plan_billing_mode holds the billing mode the same way.
    Name, description, article code and max amount do not touch billing. A unit
    sent with its current value, as the edit dialog does, is no change, and a
    unit the offering type does not let anyone edit is ignored on update anyway.
    """
    if "unit" in plugins.manager.get_plan_fields_that_cannot_be_edited(
        plan.offering.type
    ):
        return
    if (
        "unit" in attrs
        and attrs["unit"] != plan.unit
        and models.Resource.objects.filter(plan=plan).exists()
    ):
        raise rf_exceptions.ValidationError(
            {"unit": _("Unit cannot be changed while resources use this plan.")}
        )


def update_plan_details(plan, data):
    plan_fields_that_cannot_be_edited = (
        plugins.manager.get_plan_fields_that_cannot_be_edited(plan.offering.type)
    )
    PLAN_FIELDS = {
        "name",
        "description",
        "unit",
        "max_amount",
        "article_code",
        "billing_mode",
    }.difference(set(plan_fields_that_cannot_be_edited))

    if "billing_mode" in data:
        validate_plan_billing_mode(plan.offering, data["billing_mode"], plan=plan)

    for key in PLAN_FIELDS:
        if key in data:
            setattr(plan, key, data.get(key))
    plan.save()


class OfferingLocationUpdateSerializer(serializers.ModelSerializer):
    latitude = serializers.FloatField()
    longitude = serializers.FloatField()

    class Meta:
        model = models.Offering
        fields = (
            "latitude",
            "longitude",
        )


class OfferingDescriptionUpdateSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    class Meta:
        model = models.Offering
        fields = ("category",)

        related_paths = {
            "category": ("uuid", "title"),
        }

        extra_kwargs = {
            "category": {
                "lookup_field": "uuid",
                "view_name": "marketplace-category-detail",
            },
        }


class OfferingOverviewUpdateSerializer(
    core_serializers.SlugSerializerMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    # full_description is TextField-backed, hence unbounded.
    description = core_serializers.HTMLCleanField(
        required=False, allow_blank=True, max_length=DESCRIPTION_LENGTH
    )
    full_description = core_serializers.HTMLCleanField(required=False, allow_blank=True)

    class Meta:
        model = models.Offering
        fields = (
            "name",
            "description",
            "full_description",
            "privacy_policy_link",
            "helpdesk_url",
            "documentation_url",
            "access_url",
            "getting_started",
            "integration_guide",
            "slug",
            "backend_id",
        )


class OfferingOptionsUpdateSerializer(serializers.ModelSerializer):
    options = OfferingOptionsSerializer()

    class Meta:
        model = models.Offering
        fields = ("options",)

    def validate_options(self, options):
        k8s_sites.check_offering_sites(options, self.instance.customer)
        # Plain limit components only: a prepaid one is priced per period in
        # a table of its own, where a calculated quantity has no place.
        derived_limits.validate_derived_components(
            options.get("options"),
            set(
                self.instance.components.filter(
                    billing_type=BillingTypes.LIMIT
                ).values_list("type", flat=True)
            ),
        )
        # A resource option changing a formula input takes its formulas from
        # the order option, which therefore has to stay, and its bounds, which
        # follow the order option's.
        self._resource_options = k8s_egress.pair_resource_options(
            derived_limits.pair_resource_options(
                self.instance.resource_options, options.get("options")
            ),
            options.get("options"),
        )
        # A resource option may name an order cidr option, which must stay.
        network_options.validate_option_references(
            (self.instance.resource_options or {}).get("options"),
            options.get("options"),
        )
        return options

    def update(self, instance, validated_data):
        if getattr(self, "_resource_options", None) is not None:
            instance.resource_options = self._resource_options
        instance = super().update(instance, validated_data)
        k8s_egress.backfill_resource_values(instance)
        return instance


class OfferingTypeUpdateSerializer(serializers.ModelSerializer):
    # The legacy site-agent name is accepted and stored as the canonical one.
    type = serializers.ChoiceField(
        choices=sorted(SWAPPABLE_OFFERING_TYPES | {LEGACY_SITE_AGENT_OFFERING})
    )

    class Meta:
        model = models.Offering
        fields = ("type",)

    def validate_type(self, offering_type):
        return normalize_offering_type(offering_type)

    def validate(self, attrs):
        if (
            self.instance is not None
            and normalize_offering_type(self.instance.type)
            not in SWAPPABLE_OFFERING_TYPES
        ):
            raise serializers.ValidationError(
                _(
                    "Offering type can only be changed when the current type is one of: %(types)s."
                )
                % {"types": ", ".join(sorted(SWAPPABLE_OFFERING_TYPES))}
            )
        return attrs


class OfferingResourceOptionsUpdateSerializer(serializers.ModelSerializer):
    resource_options = OfferingOptionsSerializer(for_resource=True)

    class Meta:
        model = models.Offering
        fields = ("resource_options",)

    def validate_resource_options(self, resource_options):
        k8s_sites.check_offering_sites(resource_options, self.instance.customer)
        order_options = (self.instance.options or {}).get("options")
        resource_options = k8s_egress.pair_resource_options(
            derived_limits.pair_resource_options(resource_options, order_options),
            order_options,
        )
        network_options.validate_option_references(
            resource_options.get("options"), order_options
        )
        self._check_changed_values_are_kept(resource_options, order_options)
        usage_components = self.instance.components.filter(
            billing_type=BillingTypes.USAGE
        )
        display_limits.validate_components(
            resource_options,
            {component.type for component in usage_components},
            {
                component.type
                for component in usage_components
                if component.spending_limit_periods
            },
        )
        return resource_options

    def _check_changed_values_are_kept(self, resource_options, order_options):
        """Refuse to drop a paired option while resources hold a changed value.

        Without the pairing, a value changed after ordering stops counting and
        the resource's limits would fall back to the ordered value on their
        next change, without an order for it. The option can go once no
        resource of the offering holds a value different from its ordered one.
        """
        removed = derived_limits.paired_resource_options(
            self.instance.resource_options, order_options
        ) - derived_limits.paired_resource_options(resource_options, order_options)
        for name in sorted(removed):
            resources = (
                models.Resource.objects.filter(
                    offering=self.instance, options__has_key=name
                )
                .exclude(state=models.Resource.States.TERMINATED)
                .only("options", "attributes")
            )
            changed = sum(
                1
                for resource in resources
                if str(resource.options.get(name))
                != str((resource.attributes or {}).get(name))
            )
            if changed:
                raise serializers.ValidationError(
                    _(
                        "Option %(name)s cannot be removed or re-paired: "
                        "%(count)s resource(s) hold a value changed since "
                        "ordering, which their limits are calculated from."
                    )
                    % {"name": name, "count": changed}
                )

    def update(self, instance, validated_data):
        instance = super().update(instance, validated_data)
        # Resources created before a k8s_egress_rules option was added get
        # the rules they were ordered with.
        k8s_egress.backfill_resource_values(instance)
        return instance


class OfferingComplianceChecklistUpdateSerializer(serializers.ModelSerializer):
    compliance_checklist = serializers.SlugRelatedField(
        queryset=checklist_models.Checklist.objects.filter(
            checklist_type=checklist_enums.ChecklistTypes.OFFERING_COMPLIANCE
        ),
        slug_field="uuid",
        required=False,
        allow_null=True,
    )

    class Meta:
        model = models.Offering
        fields = ("compliance_checklist",)


def update_or_create_service_settings_for_offering(
    offering: models.Offering, service_attributes: dict, certificate: str | None = None
):
    service_type = plugins.manager.get_service_type(offering.type)

    if not service_type:
        return

    if not offering.scope:
        offering.scope = structure_models.ServiceSettings.objects.create(
            name=offering.name,
            customer=offering.customer,
            type=service_type,
            shared=offering.shared,
        )
        # The scope only: a whole-row save would put back the caller's copy of
        # every other column.
        offering.save(update_fields=["content_type", "object_id", "modified"])

    # None leaves the certificate alone: the integration form edits one field
    # at a time, and an edit of any other field used to clear it.
    if certificate:
        offering.scope.options["certificate"] = certificate
    elif certificate is not None:
        offering.scope.options.pop("certificate", None)

    offering.scope.save()

    if not service_attributes:
        return

    options_serializer_class = get_options_serializer_class(service_type)
    options_serializer = options_serializer_class(
        instance=offering.scope, data=service_attributes
    )
    for field in options_serializer.fields.values():
        field.required = False
        field.default = serializers.empty
    options_serializer.is_valid(raise_exception=True)
    update_fields = set()
    for key in (
        "backend_url",
        "username",
        "password",
        "domain",
        "token",
        "options",
    ):
        if key not in service_attributes and key != "options":
            continue
        value = options_serializer.validated_data.get(key)
        if value == serializers.empty:
            continue
        if key == "options":
            if isinstance(value, dict):
                offering.scope.options.update(value)
        else:
            setattr(offering.scope, key, value)
        update_fields.add(key)
    if update_fields:
        offering.scope.save(update_fields=update_fields)


class OfferingIntegrationUpdateSerializer(serializers.ModelSerializer):
    service_attributes = serializers.JSONField(required=False)
    secret_options = MergedSecretOptionsSerializer(required=False)
    plugin_options = MergedPluginOptionsSerializer(required=False)
    agent_configuration = site_agent_configuration.AgentConfigurationSerializer(
        required=False,
        help_text=_("Replaces the whole agent configuration of a site agent offering."),
    )

    class Meta:
        model = models.Offering
        fields = (
            "secret_options",
            "plugin_options",
            "agent_configuration",
            "service_attributes",
            "backend_id",
        )

    def to_internal_value(self, data):
        if isinstance(data, dict) and self.instance is not None:
            refuse_agent_configuration_of_other_types(
                normalize_offering_type(self.instance.type),
                data.get("agent_configuration"),
            )
            if "agent_configuration" in data:
                data = {
                    **data,
                    "agent_configuration": site_agent_configuration.with_first_role_settings(
                        self.instance, data["agent_configuration"]
                    ),
                }
        return super().to_internal_value(data)

    def validate(self, attrs):
        request = self.context["request"]
        if not has_staff_access(request):
            plugin_options = attrs.get("plugin_options", {})
            if "disabled_resource_actions" in plugin_options:
                # Check if it's actually changing
                old_value = self.instance.plugin_options.get(
                    "disabled_resource_actions", []
                )
                new_value = plugin_options["disabled_resource_actions"]
                if old_value != new_value:
                    raise rf_exceptions.ValidationError(
                        {
                            "plugin_options": _(
                                "Only staff can change list of disabled actions."
                            )
                        }
                    )
        validate_staff_only_plugin_options(
            request, self.instance, attrs.get("plugin_options", {})
        )
        validate_uses_robot_accounts(self.instance, attrs.get("plugin_options", {}))
        validate_api_key_options(self.instance, attrs.get("plugin_options", {}))
        if "agent_configuration" in attrs:
            validate_agent_configuration_scope(
                self.instance.type,
                attrs["agent_configuration"],
                self.instance.components.values_list("type", flat=True),
            )
        self._joining_offerings = self._validate_account_scope_switch(
            attrs.get("plugin_options", {})
        )
        self._move_certificate_to_secret_options(attrs)
        return attrs

    def _move_certificate_to_secret_options(self, attrs):
        """The OpenStack discovery wizard sends the API certificate with the
        other service attributes; it belongs with the secret option, which is
        validated and kept in step with the service settings."""
        service_attributes = attrs.get("service_attributes") or {}
        if "certificate" not in service_attributes:
            return
        certificate = service_attributes.pop("certificate") or ""
        if certificate:
            try:
                core_validators.validate_x509_certificate(certificate)
            except ValidationError as e:
                raise rf_exceptions.ValidationError(
                    {"service_attributes": {"certificate": e.messages}}
                )
        attrs.setdefault("secret_options", {}).setdefault(
            "openstack_api_tls_certificate", certificate
        )

    def _validate_account_scope_switch(self, plugin_options) -> list | None:
        """Refuse moving this offering into provider scope while usernames disagree.

        Joining the provider's shared accounts backs each account of this
        offering with the person's provider account, so it is refused -- as the
        provider-level switch is -- while anyone holds a different username here
        than on the offerings already sharing accounts. Returns the offerings
        sharing accounts once this one joins, or None when it does not join.
        """
        offering = self.instance
        if "account_scope" not in plugin_options or offering.uses_provider_accounts:
            return None
        provider = offering.service_provider
        if provider is None:
            return None
        new_options = dict(offering.plugin_options or {})
        if plugin_options["account_scope"] == "":
            new_options.pop("account_scope", None)
        else:
            new_options["account_scope"] = plugin_options["account_scope"]
        scope = offering.resolve_account_setting_with_source(
            "account_scope", plugin_options=new_options
        )[0]
        if scope != AccountScopes.PROVIDER:
            return None
        offerings = [
            other
            for other in models.Offering.objects.filter(
                customer_id=offering.customer_id
            ).select_related("customer__serviceprovider")
            if other.pk != offering.pk and other.uses_provider_accounts
        ] + [offering]
        conflicts = accounts_utils.provider_username_conflicts(
            provider, offerings=offerings
        )
        if conflicts:
            raise rf_exceptions.ValidationError(
                {
                    "plugin_options": {
                        "account_scope": [
                            _(
                                "%(count)d user(s) hold a different username on "
                                "this offering than on the offerings of this "
                                "provider that share accounts. Resolve them with "
                                "the adopt_provider_accounts action first."
                            )
                            % {"count": len(conflicts)}
                        ]
                    }
                }
            )
        return offerings

    def get_fields(self):
        fields = super().get_fields()
        for field in fields.values():
            if hasattr(field, "fields"):
                for subfield in field.fields.values():
                    subfield.default = serializers.empty
        return fields

    def _update_service_attributes(self, instance, validated_data):
        service_attributes = validated_data.pop("service_attributes", {})
        # Only a request that names the certificate changes it; see validate().
        certificate = validated_data.get("secret_options", {}).get(
            "openstack_api_tls_certificate"
        )

        update_or_create_service_settings_for_offering(
            instance, service_attributes, certificate
        )

        if instance.scope and instance.scope.state == CoreStates.CREATION_SCHEDULED:
            transaction.on_commit(
                lambda: ServiceSettingsCreateExecutor.execute(instance.scope)
            )

    def _update_secret_options(self, instance, validated_data) -> set[str]:
        """Merge the sent secret options; returns the columns to save."""
        secret_options = validated_data.pop("secret_options", {})
        for key, value in secret_options.items():
            instance.secret_options[key] = value
        return {"secret_options"} if secret_options else set()

    def _update_plugin_options(self, instance, validated_data) -> set[str]:
        """Merge the sent plugin options; returns the columns to save."""
        plugin_options = validated_data.pop("plugin_options", {})
        for key, value in plugin_options.items():
            if value == "" and key in models.Offering.ACCOUNT_SETTING_DEFAULTS:
                # Options are merged key by key, so leaving a key out keeps it;
                # a blank account setting is how its override is removed and
                # the provider value inherited again.
                instance.plugin_options.pop(key, None)
                continue
            if key == "grace_period_days" and value is None:
                # Null clears the offering length so the project clock is
                # inherited again. Storing JSON null would look set.
                instance.plugin_options.pop(key, None)
                continue
            if isinstance(value, datetime.date | datetime.datetime):
                value = value.isoformat()
            instance.plugin_options[key] = value
        if "grace_period_days" in plugin_options:
            # The new key replaces the legacy flag. Left behind, a true flag
            # would keep the offering at 0 once the length is cleared, while
            # the length reads as inherited.
            instance.plugin_options.pop("disable_grace_period", None)
        return {"plugin_options"} if plugin_options else set()

    @transaction.atomic
    def update(self, instance, validated_data):
        # The row is locked and its options columns re-read, so that what is
        # merged into and checked against is what is stored now, not the copy
        # get_object() read before validation; a component renamed or removed
        # meanwhile rewrites backend_components under the same lock. Only the
        # columns this request changes are written: a whole-row save would put
        # back the copy of the rest, undoing a concurrent change to it.
        models.Offering.objects.select_for_update().only("pk").get(pk=instance.pk)
        # Refreshed rather than assigned, so the field tracker takes the stored
        # values as its baseline too: a plugin_options change committed meanwhile
        # is not this save's change, and its handlers must not run again.
        instance.refresh_from_db(
            fields=["plugin_options", "secret_options", "agent_configuration"]
        )
        update_fields = {"modified"}
        agent_configuration_changed = False
        if "agent_configuration" in validated_data:
            agent_configuration = validated_data.pop("agent_configuration")
            stored = instance.agent_configuration
            validate_agent_configuration_trust(
                self.context["request"],
                instance,
                None,
                stored,
                agent_configuration,
            )
            agent_configuration_changed = agent_configuration != stored
            site_agent_configuration.validate_component_types(
                agent_configuration,
                instance.components.values_list("type", flat=True),
            )
            instance.agent_configuration = agent_configuration
            update_fields.add("agent_configuration")
        self._update_service_attributes(instance, validated_data)
        update_fields |= self._update_secret_options(instance, validated_data)
        update_fields |= self._update_plugin_options(instance, validated_data)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
            update_fields.add(attr)
        instance.save(update_fields=sorted(update_fields))
        offering = instance
        if agent_configuration_changed:
            site_agent_configuration.record_change(
                offering, self.context["request"].user
            )
        joining = getattr(self, "_joining_offerings", None)
        if joining:
            # Validation refused an ambiguous switch; a clean one still has to
            # back the offering's existing accounts, or they would stay
            # per-offering while only new ones share the provider account.
            adopted = accounts_utils.adopt_provider_accounts(
                offering.service_provider, offerings=joining
            )
            logger.info(
                "Offering %s joined its provider's accounts; adopted %s",
                offering,
                adopted,
            )
        return offering


class _OfferingProfileRoleSerializer(serializers.Serializer):
    """Inline role descriptor exposed inside OfferingProfile responses."""

    uuid = serializers.CharField()
    name = serializers.CharField()
    content_type = serializers.CharField(allow_null=True)
    description = serializers.CharField(allow_blank=True)


class OfferingProfileSerializer(serializers.ModelSerializer):
    roles = serializers.SerializerMethodField()
    offerings_count = serializers.SerializerMethodField()

    class Meta:
        model = models.OfferingProfile
        fields = (
            "uuid",
            "name",
            "description",
            "roles",
            "offerings_count",
            "created",
            "modified",
        )
        read_only_fields = ("uuid", "created", "modified")

    @extend_schema_field(_OfferingProfileRoleSerializer(many=True))
    def get_roles(self, obj):
        return [
            {
                "uuid": r.uuid.hex,
                "name": r.name,
                "content_type": (
                    "resource_project"
                    if r.content_type and r.content_type.model == "resourceproject"
                    else getattr(r.content_type, "model", None)
                ),
                "description": r.description or "",
            }
            for r in obj.roles.select_related("content_type").all()
        ]

    def get_offerings_count(self, obj) -> int:
        return obj.offerings.count()


class OfferingProfileRoleAssignSerializer(serializers.Serializer):
    role = serializers.UUIDField(help_text="Role UUID to add or remove.")


class OfferingProfileBindSerializer(serializers.Serializer):
    profile = serializers.UUIDField(
        allow_null=True,
        required=False,
        help_text="OfferingProfile UUID to bind to. Pass null to unbind.",
    )


class OfferingRoleSerializer(serializers.ModelSerializer):
    offering = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Offering.objects.all(),
        write_only=True,
        required=False,
        help_text="Offering UUID — pin role to this single offering.",
    )
    content_type_input = serializers.ChoiceField(
        write_only=True,
        required=False,
        choices=["resource", "resource_project"],
        source="content_type",
        help_text="Scope on create: 'resource' or 'resource_project'.",
    )
    content_type = serializers.SerializerMethodField()
    offering_uuid = serializers.SerializerMethodField()
    offering_name = serializers.SerializerMethodField()
    permissions = serializers.SerializerMethodField()

    class Meta:
        model = permission_models.Role
        fields = (
            "uuid",
            "name",
            "description",
            "content_type",
            "content_type_input",
            "offering",
            "offering_uuid",
            "offering_name",
            "is_active",
            "permissions",
        )
        read_only_fields = ("uuid", "is_active")

    def get_content_type(self, obj) -> str | None:
        if obj.content_type is None:
            return None
        if obj.content_type.model == "resourceproject":
            return "resource_project"
        return obj.content_type.model

    def _get_offering_for_request(self, obj):
        """Return the offering this role appears under in the current API
        scope: prefer the one targeted by the ?offering_uuid filter; fall
        back to a deterministic 'first by id' pick when no filter exists.
        """
        offering_ct = ContentType.objects.get_for_model(models.Offering)
        request = self.context.get("request")
        offering_uuid = request.query_params.get("offering_uuid") if request else None
        availabilities = obj.availability.filter(content_type=offering_ct)
        # Name only an offering the caller sees (the view passes them; None
        # means every offering, for staff and support).
        visible = self.context.get("visible_offering_ids")
        if visible is not None:
            availabilities = availabilities.filter(visible.on("object_id"))
        if offering_uuid:
            try:
                offering = models.Offering.objects.get(uuid=offering_uuid)
            except (models.Offering.DoesNotExist, ValueError):
                pass
            else:
                if availabilities.filter(object_id=offering.id).exists():
                    return offering
        availability = availabilities.order_by("object_id").first()
        if availability:
            return models.Offering.objects.filter(id=availability.object_id).first()
        return None

    def get_offering_uuid(self, obj) -> str | None:
        offering = self._get_offering_for_request(obj)
        return offering.uuid.hex if offering else None

    def get_offering_name(self, obj) -> str | None:
        offering = self._get_offering_for_request(obj)
        return offering.name if offering else None

    def get_permissions(self, obj) -> list[str]:
        return list(obj.permissions.values_list("permission", flat=True))

    def validate_content_type_input(self, value):
        if value not in TYPE_MAP:
            raise rf_exceptions.ValidationError(f"Invalid content type: {value}")
        app_label, model_name = TYPE_MAP[value]
        return ContentType.objects.get_by_natural_key(app_label, model_name)

    def validate(self, attrs):
        offering = attrs.get("offering")
        content_type = attrs.get("content_type")
        name = attrs.get("name")

        if self.instance is None:
            if not content_type:
                raise rf_exceptions.ValidationError(
                    {"content_type_input": "This field is required on create."}
                )
            if not offering:
                raise rf_exceptions.ValidationError(
                    {"offering": "This field is required on create."}
                )
        else:
            # Update — content_type / offering are immutable.
            attrs.pop("content_type", None)
            attrs.pop("offering", None)
            content_type = self.instance.content_type
            offering = self._get_offering_for_request(self.instance)

        # Check for duplicate role name within the same offering
        if name and content_type and offering:
            offering_ct = ContentType.objects.get_for_model(models.Offering)
            qs = permission_models.Role.objects.filter(
                name=name,
                content_type=content_type,
                availability__content_type=offering_ct,
                availability__object_id=offering.id,
            )
            if self.instance is not None:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise rf_exceptions.ValidationError(
                    f"A role with name '{name}' already exists for this offering."
                )

        # Validate offering has resource projects enabled if content_type is resource_project
        if self.instance is None and offering and content_type:
            model_class = content_type.model_class()
            if (
                model_class == models.ResourceProject
                and not offering.plugin_options.get("enable_resource_projects")
            ):
                raise rf_exceptions.ValidationError(
                    "Resource projects are not enabled for this offering."
                )

        return attrs


class OfferingPermissionSerializer(
    structure_serializers.BasePermissionSerializer,
):
    offering = serializers.HyperlinkedRelatedField(
        source="scope",
        view_name="marketplace-provider-offering-detail",
        read_only=True,
        lookup_field="uuid",
    )
    offering_name = serializers.CharField(read_only=True, source="scope.name")
    offering_slug = serializers.CharField(read_only=True, source="scope.slug")
    offering_uuid = serializers.UUIDField(read_only=True, source="scope.uuid")

    class Meta(structure_serializers.BasePermissionSerializer.Meta):
        model = UserRole
        fields = (
            "url",
            "pk",
            "created",
            "expiration_time",
            "created_by",
            "offering",
            "offering_uuid",
            "offering_slug",
            "offering_name",
        ) + structure_serializers.BasePermissionSerializer.Meta.fields
        protected_fields = ("offering", "user", "created_by", "created")
        view_name = "marketplace-offering-permission-detail"
        extra_kwargs = {
            "user": {
                "view_name": "user-detail",
                "lookup_field": "uuid",
                "read_only": True,
            },
            "created_by": {
                "view_name": "user-detail",
                "lookup_field": "uuid",
                "read_only": True,
            },
            "role": {
                "view_name": "role-detail",
                "lookup_field": "uuid",
                "read_only": True,
            },
        }


class OfferingPermissionLogSerializer(OfferingPermissionSerializer):
    class Meta(OfferingPermissionSerializer.Meta):
        view_name = "marketplace-offering-permission-log-detail"


class BaseItemSerializer(
    core_serializers.RestrictedSerializerMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    plan = PublicPlanField(
        lookup_field="uuid",
        lookup_url_kwarg="plan_uuid",
        view_name="marketplace-public-offering-plan-detail",
        queryset=models.Plan.objects.all(),
        required=False,
    )

    class Meta:
        fields = (
            "offering",
            "offering_name",
            "offering_uuid",
            "offering_description",
            "offering_image",
            "offering_thumbnail",
            "offering_type",
            "offering_shared",
            "offering_billable",
            "offering_plugin_options",
            "provider_name",
            "provider_uuid",
            "provider_slug",
            "provider_description",
            "category_title",
            "category_uuid",
            "category_icon",
            "plan",
            "plan_unit",
            "plan_name",
            "plan_uuid",
            "plan_description",
            "attributes",
            "limits",
            "uuid",
            "created",
            "modified",
        )
        related_paths = {
            "offering": (
                "name",
                "uuid",
                "description",
                "image",
                "thumbnail",
                "type",
                "shared",
                "billable",
                "plugin_options",
            ),
            "plan": ("unit", "uuid", "name", "description"),
        }
        protected_fields = ("offering",)
        extra_kwargs = {
            "offering": {
                "lookup_field": "uuid",
                "view_name": "marketplace-public-offering-detail",
            },
        }

    provider_name = serializers.ReadOnlyField(source="offering.customer.name")
    provider_uuid = serializers.UUIDField(
        read_only=True, source="offering.customer.uuid"
    )
    provider_slug = serializers.ReadOnlyField(
        read_only=True, source="offering.customer.slug"
    )
    provider_description = serializers.ReadOnlyField(
        source="offering.customer.description"
    )
    category_title = serializers.ReadOnlyField(source="offering.category.title")
    category_icon = serializers.ImageField(
        source="offering.category.icon", read_only=True
    )
    category_uuid = serializers.UUIDField(
        read_only=True, source="offering.category.uuid"
    )
    offering_thumbnail = serializers.ImageField(
        source="offering.thumbnail", read_only=True
    )
    offering_image = serializers.ImageField(source="offering.image", read_only=True)

    def validate_offering(self, offering):
        if not offering.state == OfferingStates.ACTIVE:
            raise rf_exceptions.ValidationError(_("Offering is not available."))
        return offering

    def validate(self, attrs):
        offering = attrs.get("offering")
        plan = attrs.get("plan")

        if not offering:
            if not self.instance:
                raise rf_exceptions.ValidationError(
                    {"offering": _("This field is required.")}
                )
            offering = self.instance.offering

        if plan:
            if plan.offering != offering:
                raise rf_exceptions.ValidationError(
                    {"plan": _("This plan is not available for selected offering.")}
                )

            validate_plan(plan)

        if offering.options:
            attributes = validate_options(
                model_lists.selection_options(
                    offering, offering.options.get("options", {})
                ),
                attrs.get("attributes"),
            )
            model_lists.validate_selection(offering, attributes)
            # Pre-shared keys sent with the values: stored encrypted against
            # the order's resource once it exists, never in its attributes.
            self._option_secrets = get_submitted_secrets(
                offering.options.get("options", {}), attrs.get("attributes")
            )
            if "attributes" in attrs:
                attrs["attributes"] = attributes
            limits = utils.apply_derived_limits(
                attrs.get("limits"), offering, attributes, plan=plan
            )
            if limits is not attrs.get("limits"):
                attrs["limits"] = limits
        if "attributes" in attrs:
            attrs["attributes"] = network_options.strip_secrets(
                offering, attrs["attributes"]
            )

        limits = attrs.get("limits")
        if limits:
            if offering.parent:
                parent_component_types = set(
                    offering.parent.components.values_list("type", flat=True)
                )
                limits = {
                    k: v for k, v in limits.items() if k not in parent_component_types
                }
                attrs["limits"] = limits
            if limits:
                utils.validate_limits(
                    limits, offering, is_creation=True, plan=attrs.get("plan")
                )
        return attrs

    def get_fields(self):
        fields = super().get_fields()
        method = self.context["view"].request.method

        if method == "GET" and "attributes" in fields:
            fields["attributes"] = serializers.JSONField(
                read_only=True, source="safe_attributes"
            )

        return fields


def validate_prepaid_duration_against_component(
    duration_in_months: int, component, field_name: str
):
    """
    Validate duration against a single component's min/max/step constraints.
    Raises serializers.ValidationError if invalid.
    """
    min_dur = component.min_prepaid_duration
    max_dur = component.max_prepaid_duration
    step = component.prepaid_duration_step or 1

    if min_dur is not None and duration_in_months < min_dur:
        raise serializers.ValidationError(
            {
                field_name: _(
                    "The selected duration of {d} months is less than the minimum "
                    "required duration of {min} months for component '{name}'."
                ).format(d=duration_in_months, min=min_dur, name=component.name)
            }
        )

    if max_dur is not None and duration_in_months > max_dur:
        raise serializers.ValidationError(
            {
                field_name: _(
                    "The selected duration of {d} months exceeds the maximum "
                    "allowed duration of {max} months for component '{name}'."
                ).format(d=duration_in_months, max=max_dur, name=component.name)
            }
        )

    if step > 1:
        base = min_dur or 0
        if (duration_in_months - base) % step != 0:
            raise serializers.ValidationError(
                {
                    field_name: _(
                        "The selected duration of {d} months is not valid for component '{name}'. "
                        "Valid durations start at {base} months with a step of {step} months "
                        "(e.g. {base}, {next}, ...)."
                    ).format(
                        d=duration_in_months,
                        name=component.name,
                        base=base,
                        step=step,
                        next=base + step,
                    )
                }
            )


def clean_option_change(order, new_options, lock=True):
    """``new_options`` of an option-change order, checked as update_options
    checks a change: known options, values offered and not hidden, and unique
    ones free. Returns them transformed, as stored.

    ``new_options`` carries the resource's full option set, so uniqueness is
    checked only for what changes: a value the resource already held, even one
    it shares with another resource from before the option was made unique,
    must not block an unrelated change. Pending update orders reserve their
    values, so with ``lock`` the check runs under the offering lock, which the
    caller's transaction holds until the order is saved.
    """
    if not isinstance(new_options, dict):
        raise serializers.ValidationError(
            {"new_options": _("Expected an object of option values.")}
        )
    resource_options = order.offering.resource_options
    if not resource_options or not resource_options.get("options"):
        raise serializers.ValidationError(
            _("Metadata for resource options is not defined.")
        )
    options = resource_options["options"]
    current_options = (order.resource.options if order.resource else None) or {}
    hidden = get_hidden_options(options, {**current_options, **new_options})
    cleaned = validate_options(
        model_lists.selection_options(order.offering, options),
        new_options,
        optional=True,
        hidden=hidden,
        stored={
            **((order.resource.attributes if order.resource else None) or {}),
            **current_options,
        },
    )
    model_lists.validate_selection(order.offering, new_options)
    if lock:
        catalog_utils.lock_offering_for_unique_options(order.offering, options)
    catalog_utils.validate_unique_options(
        order.offering,
        options,
        {
            key: value
            for key, value in cleaned.items()
            if current_options.get(key) != value
        },
        "options",
        exclude_resource=order.resource,
    )
    return cleaned


def validate_public_offering(order: models.Order, request):
    """Validate that the customer is allowed to order a public offering."""
    # Staff can override access policy restrictions
    if has_staff_access(request):
        return

    # Order is ok if organization groups are not defined for offering
    if not order.offering.organization_groups.count():
        return

    # Order is ok if consumer and provider organization groups match
    if (
        order.project.customer.organization_groups.exists()
        and order.offering.organization_groups.filter(
            id__in=order.project.customer.organization_groups.all()
        ).exists()
    ):
        return

    raise serializers.ValidationError(
        _(
            "This offering is not available for ordering due to the org group limitation."
        )
    )


def validate_private_offering(order: models.Order, request):
    """Validate that the customer is allowed to order a private offering."""
    # Staff can override access policy restrictions, unless the resource
    # would be rejected later for using private service settings of another
    # organization.
    if has_staff_access(request):
        scope = order.offering.scope
        if not isinstance(
            scope, structure_models.ServiceSettings
        ) or structure_utils.is_service_settings_available_for_project(
            scope, order.project
        ):
            return

    # Order is ok if consumer and provider organization is the same
    if order.offering.customer == order.project.customer:
        return

    # Order is ok if consumer and provider project is the same
    if order.offering.project == order.project:
        return

    raise serializers.ValidationError(
        _('Offering "%s" is not allowed in organization "%s".')
        % (order.offering.name, order.project.customer.name)
    )


def confirm_order_request_user_has_offering_consent(
    order: models.Order, request
) -> None:
    """Check that the user has accepted the offering's Terms of Service for an order request."""
    if has_support_access(request):
        return

    if not order.offering.plugin_options.get(
        "service_provider_can_create_offering_user", False
    ):
        return

    if not order.offering.has_terms_of_service():
        return

    if order.offering.check_user_consent(request.user):
        return

    accepting_terms = request.data.get("accepting_terms_of_service", False)
    if not accepting_terms:
        raise serializers.ValidationError(
            _("You must accept Terms of Service before creating orders.")
        )
    if orders_utils.order_is_previewed(order):
        # The user accepting is all the verdict needs; a preview must not
        # record a consent the user never gave by placing an order.
        return

    active_tos = order.offering.terms_of_service_configs.filter(is_active=True).first()
    version = active_tos.version if active_tos else ""
    models.UserOfferingConsent.objects.get_or_create(
        user=request.user,
        offering=order.offering,
        defaults={"version": version},
    )


class BackendMetadataSerializer(serializers.Serializer):
    state = serializers.CharField(read_only=True, help_text="Backend resource state")
    runtime_state = serializers.CharField(
        read_only=True, help_text="Runtime state of the backend resource"
    )
    action = serializers.CharField(
        read_only=True, help_text="Current action being performed"
    )
    instance_name = serializers.CharField(
        read_only=True, allow_null=True, help_text="Name of the backend instance"
    )


# Who OfferingAccessSubnetSerializer.validate lets add a default subnet. Change
# the two together.
OFFERING_ACCESS_SUBNET_CREATE_ACCESS = access.custom(
    f"Staff, or who holds {PermissionEnum.CREATE_OFFERING_ACCESS_SUBNET.value} "
    "on the offering named in the request, its organization or that "
    "organization's service provider."
)


class OfferingAccessSubnetSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    class Meta:
        model = models.OfferingAccessSubnet
        fields = (
            "uuid",
            "inet",
            "description",
            "offering",
            "offering_name",
        )
        extra_kwargs = {
            "offering": {
                "lookup_field": "uuid",
                "view_name": "marketplace-provider-offering-detail",
            },
        }
        protected_fields = ["offering"]

    inet = serializers.CharField()
    offering_name = serializers.ReadOnlyField(source="offering.name")

    def validate_inet(self, value):
        # Provider defaults may be any CIDR width; normalise and reject networks
        # with host bits set or malformed input.
        try:
            network = ipaddress.ip_network(value, strict=True)
        except ValueError as e:
            raise rf_exceptions.ValidationError(str(e))
        # A /0 default would match every address and silently neutralise the
        # concealment filter for every resource of the offering.
        if network.prefixlen == 0:
            raise rf_exceptions.ValidationError(
                _("A /0 mask is not allowed: it matches every address.")
            )
        return str(network)

    def validate(self, validated_data):
        if not self.instance:
            offering = validated_data["offering"]
            if not (offering.plugin_options or {}).get(
                "enable_resource_access_subnets"
            ):
                raise rf_exceptions.ValidationError(
                    {"offering": _("Access subnets are not enabled for this offering.")}
                )
            # Provider write access: offering manager, customer owner, or the
            # customer's service-provider manager (staff bypass in has_permission).
            scopes = [offering, offering.customer]
            service_provider = models.ServiceProvider.objects.filter(
                customer=offering.customer
            ).first()
            if service_provider is not None:
                scopes.append(service_provider)
            if not any(
                has_permission(
                    self.context["request"],
                    PermissionEnum.CREATE_OFFERING_ACCESS_SUBNET,
                    scope,
                )
                for scope in scopes
            ):
                raise PermissionDenied()

        return validated_data


class OfferingAccessSubnetExpandedSerializer(serializers.Serializer):
    """A consumer access subnet with its customer/offering context."""

    inet = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    is_staff_managed = serializers.BooleanField()
    customer_uuid = serializers.CharField()
    customer_name = serializers.CharField()
    offering_uuid = serializers.CharField()
    offering_name = serializers.CharField()


class OfferingAccessSubnetsSerializer(serializers.Serializer):
    """Aggregated access subnets of all resources of an offering."""

    expanded = OfferingAccessSubnetExpandedSerializer(many=True)
    packed = serializers.ListField(child=serializers.CharField())
    defaults = serializers.ListField(child=serializers.CharField())


class AggregatedAccessSubnetsRequestSerializer(serializers.Serializer):
    """Query parameters of the multi-offering access-subnet aggregation."""

    offering_uuid = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        help_text=_("Repeated query parameter selecting the offerings to aggregate."),
    )
    include_organization_subnets = serializers.BooleanField(
        default=False,
        help_text=_(
            "Also merge in the organization-level access subnets of customers "
            "owning non-terminated resources of the selected offerings."
        ),
    )


class OfferingDefaultAccessSubnetRowSerializer(serializers.Serializer):
    """A provider-default offering subnet with its offering context."""

    inet = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    offering_uuid = serializers.CharField()
    offering_name = serializers.CharField()


class OrganizationAccessSubnetRowSerializer(serializers.Serializer):
    """An organization-level access subnet with its customer context."""

    inet = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    customer_uuid = serializers.CharField()
    customer_name = serializers.CharField()


class AggregatedAccessSubnetsSerializer(serializers.Serializer):
    """Access subnets aggregated across several offerings."""

    expanded = OfferingAccessSubnetExpandedSerializer(many=True)
    packed = serializers.ListField(child=serializers.CharField())
    defaults = OfferingDefaultAccessSubnetRowSerializer(many=True)
    organization_subnets = OrganizationAccessSubnetRowSerializer(many=True)


def _validate_renewal_duration_against_component(
    duration_in_months: int, component, field_name: str
):
    """
    Validate renewal duration against a component's renewal-specific
    min/max/step constraints. Raises serializers.ValidationError if invalid.
    """
    min_dur = component.min_renewal_duration
    max_dur = component.max_renewal_duration
    step = component.renewal_duration_step or 1

    if min_dur is not None and duration_in_months < min_dur:
        raise serializers.ValidationError(
            {
                field_name: _(
                    "The renewal duration of {d} months is less than the minimum "
                    "allowed renewal duration of {min} months for component '{name}'."
                ).format(d=duration_in_months, min=min_dur, name=component.name)
            }
        )

    if max_dur is not None and duration_in_months > max_dur:
        raise serializers.ValidationError(
            {
                field_name: _(
                    "The renewal duration of {d} months exceeds the maximum "
                    "allowed renewal duration of {max} months for component '{name}'."
                ).format(d=duration_in_months, max=max_dur, name=component.name)
            }
        )

    if step > 1:
        base = min_dur or 0
        if (duration_in_months - base) % step != 0:
            raise serializers.ValidationError(
                {
                    field_name: _(
                        "The renewal duration of {d} months is not valid for component '{name}'. "
                        "Valid durations start at {base} months with a step of {step} months "
                        "(e.g. {base}, {next}, ...)."
                    ).format(
                        d=duration_in_months,
                        name=component.name,
                        base=base,
                        step=step,
                        next=base + step,
                    )
                }
            )


class RenewalEstimateRequestSerializer(serializers.Serializer):
    extension_months = serializers.IntegerField(
        min_value=1, max_value=MAX_RENEWAL_MONTHS
    )
    limits = serializers.DictField(child=LimitValueField(min_value=0), required=False)

    def validate(self, attrs):
        resource = self.context.get("resource")
        if resource is not None:
            extension_months = attrs.get("extension_months")
            if extension_months is not None:
                for component in resource.offering.components.filter(is_prepaid=True):
                    _validate_renewal_duration_against_component(
                        extension_months, component, "extension_months"
                    )
        return attrs


class RenewalEstimateComponentSerializer(serializers.Serializer):
    component_type = serializers.CharField()
    component_name = serializers.CharField()
    billing_type = serializers.CharField()
    billing_period = serializers.CharField(allow_null=True)
    term = serializers.ChoiceField(
        choices=RenewalTerms.CHOICES,
        allow_null=True,
        help_text=_(
            "For a prepaid line, the term it covers: the rest of the current "
            "term, charged for a raised limit, or the extension."
        ),
    )
    # Prepaid limits are in display units (limit / factor), which can be
    # fractional, e.g. 1.5 GB of RAM.
    current_limit = serializers.FloatField()
    new_limit = serializers.FloatField()
    unit_price = serializers.DecimalField(max_digits=22, decimal_places=10)
    measured_unit = serializers.CharField(allow_blank=True)
    period_description = serializers.CharField()
    period_start = serializers.DateField(allow_null=True)
    period_end = serializers.DateField(allow_null=True)
    days = serializers.IntegerField(
        allow_null=True,
        help_text=_(
            "For the rest of the current term, the days left to period_end. "
            "Null for the extension and for limit-based components."
        ),
    )
    months_exact = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        allow_null=True,
        help_text=_(
            "For a prepaid line, the calendar months it is priced for, a "
            "partial month as the fraction of its own days: whole months for "
            "the extension. Null for limit-based components."
        ),
    )
    quantity = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        allow_null=True,
        help_text=_("For a prepaid line, the units charged: limit x months_exact."),
    )
    total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_("The line's price before any volume discount."),
    )
    discount_percent = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_(
            "The volume discount the invoice will give this line, in percent. "
            "0 when there is none, or when it is deferred."
        ),
    )
    discount_total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_("The volume discount on this line, as a positive amount."),
    )
    discount_deferred = serializers.BooleanField(
        help_text=_(
            "A volume discount may apply on the invoice that cannot be priced "
            "now, because it is aggregated over the organization's resources."
        )
    )


class LimitChangeEstimateRequestSerializer(serializers.Serializer):
    limits = serializers.DictField(child=LimitValueField(min_value=0))


class LimitChangeEstimateLineSerializer(serializers.Serializer):
    component_type = serializers.CharField()
    component_name = serializers.CharField()
    # In display units (limit / factor), which can be fractional.
    current_limit = serializers.FloatField()
    new_limit = serializers.FloatField()
    unit_price = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_("The plan's price per unit per month."),
    )
    measured_unit = serializers.CharField(allow_blank=True)
    period_start = serializers.DateField()
    period_end = serializers.DateField()
    months = serializers.IntegerField(
        help_text=_(
            "The months left of the term, a partial month counted as a whole "
            "one. Kept for older clients: the line is priced on months_exact."
        )
    )
    months_exact = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_(
            "The calendar months left of the term, which the line is priced "
            "for: whole months counted back from the end date, and the days "
            "left over as the fraction of the month they fall in."
        ),
    )
    days = serializers.IntegerField(help_text=_("The days left of the term."))
    quantity = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_(
            "The units charged: the limit difference x months_exact; negative "
            "for a credit."
        ),
    )
    total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_(
            "The line's price before any volume discount; negative for a credit."
        ),
    )
    discount_percent = serializers.DecimalField(max_digits=22, decimal_places=10)
    discount_total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_("The volume discount on this line, with the line's sign."),
    )
    discount_deferred = serializers.BooleanField(
        help_text=_(
            "A volume discount may apply on the invoice that cannot be priced "
            "now, because it is aggregated over the organization's resources."
        )
    )


class LimitChangeEstimateResponseSerializer(serializers.Serializer):
    lines = LimitChangeEstimateLineSerializer(many=True)
    remaining_months = serializers.IntegerField(
        help_text=_(
            "The months left of the term, a partial month counted as a whole "
            "one. Kept for older clients: the change is priced on "
            "remaining_months_exact."
        )
    )
    remaining_months_exact = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_(
            "The calendar months left of the term, a partial month as the "
            "fraction of its own days, which the change is priced for."
        ),
    )
    remaining_days = serializers.IntegerField(help_text=_("The days left of the term."))
    end_date = serializers.DateField(allow_null=True)
    new_end_date = serializers.DateField(
        allow_null=True,
        help_text=_(
            "The end date after the change: later than end_date when the "
            "offering moves the end date out for a lowered limit instead of "
            "crediting it."
        ),
    )
    discount_total = serializers.DecimalField(max_digits=22, decimal_places=10)
    total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_(
            "What the limit change is charged now, less known discounts; "
            "negative for a credit."
        ),
    )


class RenewalEstimateResponseSerializer(serializers.Serializer):
    components = RenewalEstimateComponentSerializer(many=True)
    subscription_total = serializers.DecimalField(max_digits=22, decimal_places=10)
    limit_change_total = serializers.DecimalField(max_digits=22, decimal_places=10)
    discount_total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_("The volume discounts known now, as a positive amount."),
    )
    discount_deferred = serializers.BooleanField(
        help_text=_(
            "A volume discount aggregated over the organization's resources may "
            "still lower the invoice."
        )
    )
    total = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text=_("What the renewal is charged: the totals less discount_total."),
    )
    remaining_days = serializers.IntegerField()
    paid_up_end_date = serializers.DateField(
        help_text=_(
            "Where the extension starts: the current end date, or later when "
            "the renewal only lowers limits and the offering's "
            "renewal_limit_decrease_policy spreads the value already paid for "
            "the rest of the current term over the lower limits."
        )
    )
    new_end_date = serializers.DateField()


class OfferingBackendIdRulesUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Offering
        fields = ("backend_id_rules",)

    def validate_backend_id_rules(self, value):
        catalog_utils.validate_backend_id_rules(value)
        return value


class CheckUniqueBackendIDSerializer(serializers.Serializer):
    backend_id = serializers.CharField(
        required=True, max_length=255, help_text="Backend identifier to check"
    )
    check_all_offerings = serializers.BooleanField(
        required=False, default=False, help_text="Check across all offerings"
    )
    use_offering_rules = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Apply the offering's backend_id_rules for format and uniqueness validation",
    )


class CheckUniqueBackendIDResponseSerializer(serializers.Serializer):
    is_unique = serializers.BooleanField(help_text="Whether the backend ID is unique")
    is_valid_format = serializers.BooleanField(
        required=False,
        allow_null=True,
        help_text="Whether the backend ID matches the offering's format regex (null if no rules configured)",
    )
    errors = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="List of validation error messages",
    )


class AdjustResourceDatesSerializer(serializers.Serializer):
    start_date = serializers.DateField(
        help_text=_("New start date of the originating order."),
    )
    end_date = serializers.DateField(
        help_text=_("New end date of the resource."),
    )
    comment = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=500,
        help_text=_("Optional reason captured in the audit trail."),
    )

    def validate(self, attrs):
        if attrs["start_date"] >= attrs["end_date"]:
            raise serializers.ValidationError(
                {"end_date": _("End date must be after start date.")}
            )
        if attrs["end_date"] < timezone.now().date():
            raise serializers.ValidationError(
                {"end_date": _("End date must not be in the past.")}
            )
        return attrs


class ServiceProviderSignatureSerializer(serializers.Serializer):
    customer = serializers.SlugRelatedField(
        queryset=structure_models.Customer.objects.all(),
        slug_field="uuid",
        help_text="Service provider customer UUID",
    )
    data = serializers.CharField(
        help_text="JWT-encoded data signed with the service provider's API secret code"
    )
    dry_run = serializers.BooleanField(
        default=False,
        required=False,
        help_text="If true, validates the signature without executing the operation",
    )

    def validate(self, attrs):
        customer = attrs["customer"]
        service_provider = getattr(customer, "serviceprovider", None)
        api_secret_code = service_provider and service_provider.api_secret_code

        if not api_secret_code:
            raise rf_exceptions.ValidationError(_("API secret code is not set."))

        try:
            data = core_utils.decode_jwt_token(attrs["data"], api_secret_code)
            attrs["data"] = data
            return attrs
        except jwt.exceptions.DecodeError:
            raise rf_exceptions.ValidationError(_("Signature verification failed."))


class OfferingFileSerializer(
    core_serializers.RestrictedSerializerMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    class Meta:
        model = models.OfferingFile
        fields = (
            "url",
            "uuid",
            "name",
            "offering",
            "created",
            "file",
        )
        extra_kwargs = dict(
            url={"lookup_field": "uuid"},
            offering={
                "lookup_field": "uuid",
                "view_name": "marketplace-provider-offering-detail",
            },
        )


# Response of the profile_field_warnings endpoint: user profile field names
# mapped to the offerings that expose them via OfferingUserAttributeConfig.
# A raw schema, because the keys are dynamic.
PROFILE_FIELD_WARNINGS_SCHEMA = {
    "type": "object",
    "additionalProperties": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "offering_uuid": {"type": "string", "format": "uuid"},
                "offering_name": {"type": "string"},
            },
            "required": ["offering_uuid", "offering_name"],
        },
    },
}


class UserChecklistCompletionListSerializer(serializers.ListSerializer):
    """
    Handles bulk optimizations for UserChecklistCompletion collections.
    Fetches associated OfferingUser objects ONCE per page and attaches
    them to each instance so child serializers can read them without
    issuing additional queries.
    """

    def to_representation(self, data):
        items = list(data)
        scope_ids = [item.scope_object_id for item in items]
        if scope_ids:
            offering_users_map = {
                ou.id: ou
                for ou in models.OfferingUser.objects.filter(
                    id__in=scope_ids
                ).select_related("offering", "offering__customer", "user")
            }
            for item in items:
                item._offering_user_cache = offering_users_map.get(item.scope_object_id)
        return super().to_representation(items)


class ProviderUserRoleDetailsSerializer(
    UserProfileAttributeFieldsMixin, permission_serializers.UserRoleDetailsSerializer
):
    """
    A user role grant as the offering's service provider sees it: the role
    details plus the personal-data attributes the offering exposes.

    Username, full name (also as first and last name) and email are returned
    as on every list_users. Each other ``user_<attr>`` field is dropped unless
    the offering's OfferingUserAttributeConfig exposes the attribute. The
    offering comes from ``context["offering"]``; every row of a listing
    shares it.
    """

    # The parts of the full name, for backends that need them apart (e.g. a
    # Keycloak profile). Like the full name itself, they are not gated.
    user_first_name = serializers.ReadOnlyField(source="user.first_name")
    user_last_name = serializers.ReadOnlyField(source="user.last_name")

    # Profile field name -> the attribute name OfferingUserAttributeConfig uses.
    GATED_FIELD_ATTRIBUTES = {
        field_name: attr
        for attr, field_name in OfferingUserSerializer.USER_ATTRIBUTE_FIELD_MAP.items()
        if field_name in UserProfileAttributeFieldsMixin._declared_fields
    }

    class Meta(permission_serializers.UserRoleDetailsSerializer.Meta):
        fields = (
            permission_serializers.UserRoleDetailsSerializer.Meta.fields
            + tuple(UserProfileAttributeFieldsMixin._declared_fields)
            + ("user_first_name", "user_last_name")
        )

    @functools.cached_property
    def _hidden_fields(self) -> set[str]:
        exposed = set(
            models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
                self.context["offering"]
            )
        )
        return {
            field_name
            for field_name, attr in self.GATED_FIELD_ATTRIBUTES.items()
            if attr not in exposed
        }

    def to_representation(self, instance):
        data = super().to_representation(instance)
        for field_name in self._hidden_fields:
            data.pop(field_name, None)
        return data


class UserChecklistCompletionOfferingUserSerializer(serializers.ModelSerializer):
    user_full_name = serializers.CharField(source="user.full_name", read_only=True)
    user_email = serializers.EmailField(source="user.email", read_only=True)
    state = serializers.CharField(source="get_state_display", read_only=True)

    class Meta:
        model = models.OfferingUser
        fields = (
            "uuid",
            "username",
            "user_full_name",
            "user_email",
            "state",
            "is_restricted",
        )


class UserChecklistCompletionSerializer(serializers.ModelSerializer):
    """Serializer for checklist completions associated with user's offering users."""

    offering_user = serializers.SerializerMethodField()
    offering_user_uuid = serializers.SerializerMethodField()
    offering_name = serializers.SerializerMethodField()
    offering_uuid = serializers.SerializerMethodField()
    customer_provider_uuid = serializers.SerializerMethodField()
    customer_provider_name = serializers.SerializerMethodField()
    checklist_name = serializers.CharField(source="checklist.name", read_only=True)
    checklist_uuid = serializers.CharField(source="checklist.uuid", read_only=True)
    checklist_description = serializers.CharField(
        source="checklist.description", read_only=True
    )
    completion_percentage = serializers.SerializerMethodField()
    unanswered_required_questions = serializers.SerializerMethodField()

    class Meta:
        model = checklist_models.ChecklistCompletion
        list_serializer_class = UserChecklistCompletionListSerializer
        fields = (
            "uuid",
            "offering_user",
            "offering_user_uuid",
            "offering_name",
            "offering_uuid",
            "customer_provider_uuid",
            "customer_provider_name",
            "checklist_uuid",
            "checklist_name",
            "checklist_description",
            "is_completed",
            "completion_percentage",
            "unanswered_required_questions",
            "requires_review",
            "reviewed_by",
            "reviewed_at",
            "review_notes",
            "created",
            "modified",
        )
        read_only_fields = fields

    def _get_offering_user(self, obj):
        """Resolve OfferingUser from per-instance cache or the database.

        ``UserChecklistCompletionListSerializer`` populates
        ``_offering_user_cache`` in bulk for list views. For single-object
        views (or any caller that bypasses the list serializer) we fall
        back to a single query and cache the result — including misses
        — on the instance to avoid repeating it across the six method
        fields that consume it.
        """
        if hasattr(obj, "_offering_user_cache"):
            return obj._offering_user_cache
        try:
            obj._offering_user_cache = models.OfferingUser.objects.select_related(
                "offering", "user"
            ).get(id=obj.scope_object_id)
        except models.OfferingUser.DoesNotExist:
            obj._offering_user_cache = None
        return obj._offering_user_cache

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_offering_user_uuid(self, obj):
        """Get the UUID of the associated OfferingUser."""
        offering_user = self._get_offering_user(obj)
        return str(offering_user.uuid) if offering_user else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_offering_name(self, obj):
        """Get the name of the offering."""
        offering_user = self._get_offering_user(obj)
        return offering_user.offering.name if offering_user else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_offering_uuid(self, obj):
        """Get the UUID of the offering."""
        offering_user = self._get_offering_user(obj)
        return str(offering_user.offering.uuid) if offering_user else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_customer_provider_uuid(self, obj):
        """Get the UUID of the provider customer."""
        offering_user = self._get_offering_user(obj)
        return str(offering_user.offering.customer.uuid) if offering_user else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_customer_provider_name(self, obj):
        """Get the name of the provider customer."""
        offering_user = self._get_offering_user(obj)
        return offering_user.offering.customer.name if offering_user else None

    def _get_progress(self, obj):
        """The completion's progress from the answers and questions the view
        prefetched, worked out once."""
        if getattr(self, "_progress_for", None) is not obj:
            self._progress_for = obj
            self._progress = obj.get_progress(
                checklist_utils.latest_answers_by_question(obj.answers.all()),
                list(obj.checklist.questions.all()),
            )
        return self._progress

    @extend_schema_field(serializers.FloatField(min_value=0, max_value=100))
    def get_completion_percentage(self, obj):
        """Percentage of the questions shown to the user that have an answer."""
        return self._get_progress(obj).percentage

    @extend_schema_field(serializers.IntegerField(min_value=0))
    def get_unanswered_required_questions(self, obj):
        """Count of required questions shown to the user that have no answer."""
        return len(self._get_progress(obj).unanswered_required_question_ids)

    @extend_schema_field(UserChecklistCompletionOfferingUserSerializer(allow_null=True))
    def get_offering_user(self, obj):
        """Get the optimized representation of the associated OfferingUser."""
        offering_user = self._get_offering_user(obj)
        if not offering_user:
            return None
        return UserChecklistCompletionOfferingUserSerializer(
            offering_user, context=self.context
        ).data

    def validate(self, attrs):
        request = self.context["request"]
        offering_user = self.instance
        offering = offering_user.offering

        if not has_permission(
            request, PermissionEnum.UPDATE_OFFERING_USER, offering.customer
        ):
            raise rf_exceptions.PermissionDenied()

        return attrs


def validate_plan(plan: models.Plan):
    """ "
    Ensure that maximum amount of resources with current plan is not reached yet.
    """
    if not plan.is_active:
        raise rf_exceptions.ValidationError(
            {"plan": _("Plan is not available because limit has been reached.")}
        )


def get_is_service_provider(serializer, scope) -> bool:
    customer = structure_permissions._get_customer(scope)

    # Use prefetched data if available to avoid N+1 queries
    if (
        hasattr(customer, "_prefetched_objects_cache")
        and "serviceprovider" in customer._prefetched_objects_cache
    ):
        return bool(customer._prefetched_objects_cache["serviceprovider"])
    else:
        # Fallback to original query behavior
        return models.ServiceProvider.objects.filter(customer=customer).exists()


def add_service_provider(sender, fields, **kwargs):
    """Add a service provider field to the serializer."""
    fields["is_service_provider"] = serializers.SerializerMethodField()
    setattr(sender, "get_is_service_provider", get_is_service_provider)


def add_service_provider_uuid(sender, fields, **kwargs):
    """Add a service provider UUID field to the serializer."""
    fields["service_provider_uuid"] = serializers.SlugRelatedField(
        slug_field="uuid",
        source="serviceprovider",
        read_only=True,
        allow_null=True,
    )


def add_service_provider_url(sender, fields, **kwargs):
    """Add a service provider URL field to the serializer."""
    fields["service_provider"] = serializers.HyperlinkedRelatedField(
        lookup_field="uuid",
        view_name="marketplace-service-provider-detail",
        source="serviceprovider",
        read_only=True,
        allow_null=True,
    )


class ProjectHyperlinkSerializer(serializers.Serializer):
    url = serializers.HyperlinkedRelatedField(
        queryset=structure_models.Project.available_objects.all(),
        view_name="project-detail",
        lookup_field="uuid",
    )

    def to_internal_value(self, data):
        return super().to_internal_value(data)["url"]


class MoveResourceSerializer(serializers.Serializer):
    project = ProjectHyperlinkSerializer(
        write_only=True,
        help_text="Target project URL where the resource should be moved",
    )


def get_marketplace_resource_count(
    serializer, project: structure_models.Project
) -> dict[str, int]:
    # Check for bulk optimization data in context
    bulk_data = serializer.context.get("bulk_data", {})
    if "marketplace_resource_counts" in bulk_data:
        return bulk_data["marketplace_resource_counts"].get(project.id, {})

    # Fallback to per-project query for single object serialization (e.g. retrieve)
    counts = (
        models.Resource.objects.order_by()
        .exclude(state__in=(ResourceStates.TERMINATED,))
        .filter(
            project=project,
        )
        .values("offering__category__uuid")
        .annotate(count=Count("*"))
    )
    return {str(c["offering__category__uuid"]): c["count"] for c in list(counts)}


def add_marketplace_resource_count(sender, fields, **kwargs):
    """Add a marketplace resource count field to the serializer."""
    fields["marketplace_resource_count"] = serializers.SerializerMethodField()
    setattr(sender, "get_marketplace_resource_count", get_marketplace_resource_count)


class OfferingThumbnailSerializer(serializers.HyperlinkedModelSerializer):
    thumbnail = serializers.FileField(required=True, validators=[ImageValidator])

    class Meta:
        model = models.Offering
        fields = ("thumbnail",)


class OfferingImageSerializer(serializers.HyperlinkedModelSerializer):
    image = serializers.ImageField(required=True)

    class Meta:
        model = models.Offering
        fields = ("image",)


class MarkdownImageUploadSerializer(serializers.Serializer):
    image = serializers.ImageField(required=True, validators=[ImageValidator])

    def validate_image(self, image):
        max_bytes = config.MARKDOWN_IMAGE_MAX_SIZE_MB * 1024 * 1024
        if image.size > max_bytes:
            raise serializers.ValidationError(
                f"Image size exceeds the limit of {config.MARKDOWN_IMAGE_MAX_SIZE_MB} MB."
            )
        return image


class MarkdownImageUploadResponseSerializer(serializers.Serializer):
    url = serializers.URLField(
        help_text="Absolute URL of the uploaded image for markdown embedding."
    )


class TagsSerializer(serializers.Serializer):
    tags = serializers.SlugRelatedField(
        queryset=models.Tag.objects.all(),
        slug_field="uuid",
        required=False,
        many=True,
    )

    def save(self, **kwargs):
        offering = self.instance
        tags = self.validated_data["tags"]
        offering.tags.clear()

        if tags:
            offering.tags.add(*tags)


class ProviderOfferingCostsSerializer(serializers.Serializer):
    period = serializers.SerializerMethodField(help_text="Billing period (YYYY-MM)")
    price = serializers.SerializerMethodField(help_text="Price amount excluding tax")
    tax = serializers.SerializerMethodField(help_text="Tax amount")
    total = serializers.SerializerMethodField(help_text="Total amount including tax")

    def get_period(self, record) -> str:
        return "%s-%02d" % (record["invoice__year"], record["invoice__month"])

    def get_total(self, record) -> float:
        return round(record["computed_tax"] + record["computed_price"], 2)

    def get_price(self, record) -> float:
        return round(record["computed_price"], 2)

    def get_tax(self, record) -> float:
        return round(record["computed_tax"], 2)


class OfferingCostSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(
        source="resource__offering__uuid", help_text="UUID of the offering"
    )
    offering_name = serializers.CharField(
        source="resource__offering__name", help_text="Name of the offering"
    )
    cost = serializers.FloatField(help_text="Total cost for the offering")


class OfferingComponentStatSerializer(serializers.Serializer):
    period = serializers.SerializerMethodField()
    billing_period = serializers.SerializerMethodField()
    date = serializers.SerializerMethodField()
    usage = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()
    measured_unit = serializers.SerializerMethodField()
    type = serializers.SerializerMethodField()
    name = serializers.SerializerMethodField()

    def get_date(self, record) -> str:
        date = parse_datetime(self.get_period(record))
        # for consistency with usage resource usage reporting, assume values at the beginning of the last day
        return (
            core_utils.month_end(date)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .isoformat()
        )

    def get_usage(self, record) -> int:
        return record["total_quantity"]

    def get_period(self, record) -> str:
        return "%s-%02d" % (record["invoice__year"], record["invoice__month"])

    def get_billing_period(self, record) -> str:
        return "%s-%02d-%02d" % (record["invoice__year"], record["invoice__month"], 1)

    def get_component_attr(self, record, attrname) -> str:
        component = self.context["offering_components_map"].get(
            record["details__offering_component_type"]
        )
        return component and getattr(component, attrname)

    def get_description(self, record) -> str:
        return self.get_component_attr(record, "description")

    def get_measured_unit(self, record) -> str:
        return self.get_component_attr(record, "measured_unit")

    def get_type(self, record) -> str:
        return self.get_component_attr(record, "type")

    def get_name(self, record) -> str:
        return self.get_component_attr(record, "name")


class CountStatsSerializer(serializers.Serializer):
    name = serializers.SerializerMethodField(help_text="Name from the record")
    uuid = serializers.SerializerMethodField(help_text="UUID from the record")
    count = serializers.SerializerMethodField(help_text="Count value from the record")

    def _get_value(self, record, name):
        for k in record.keys():
            if name in k:
                return record[k]

    def get_name(self, record) -> str:
        return self._get_value(record, "name")

    def get_uuid(self, record) -> str:
        return self._get_value(record, "uuid")

    def get_count(self, record) -> int:
        return self._get_value(record, "count")


class OfferingStateCounterSerializer(serializers.Serializer):
    state = serializers.CharField()
    count = serializers.IntegerField()


class OfferingStateCountersSerializer(serializers.Serializer):
    resources = OfferingStateCounterSerializer(many=True)
    users = OfferingStateCounterSerializer(many=True)


class OfferingStatsCounterSerializer(serializers.Serializer):
    category_uuid = serializers.UUIDField(help_text="UUID of the category")
    category_title = serializers.CharField(help_text="Title of the category")
    service_provider_name = serializers.CharField(
        help_text="Name of the service provider"
    )
    service_provider_uuid = serializers.UUIDField(
        help_text="UUID of the service provider"
    )
    count = serializers.IntegerField(help_text="Number of offerings")


class UserNationalityStatsSerializer(serializers.Serializer):
    nationality = serializers.CharField(help_text="Nationality code")
    count = serializers.IntegerField(help_text="Number of users")


class UserResidenceCountryStatsSerializer(serializers.Serializer):
    country_of_residence = serializers.CharField(help_text="Country of residence code")
    count = serializers.IntegerField(help_text="Number of users")


class ProjectCreationTrendSerializer(serializers.Serializer):
    """Monthly creation trend data point."""

    month = serializers.CharField(help_text="Month in YYYY-MM format")
    count = serializers.IntegerField(help_text="Number of items created")


class TopServiceProviderByResourcesSerializer(serializers.Serializer):
    """Service provider ranked by active resource count."""

    customer_uuid = serializers.UUIDField(help_text="UUID of the service provider")
    customer_name = serializers.CharField(help_text="Name of the service provider")
    resources_count = serializers.IntegerField(help_text="Number of active resources")
    projects_count = serializers.IntegerField(help_text="Number of distinct projects")


class MarketplaceCustomerStatsSerializer(CountStatsSerializer):
    abbreviation = serializers.SerializerMethodField(
        help_text="Customer abbreviation from the record"
    )

    def get_abbreviation(self, record) -> str:
        return self._get_value(record, "abbreviation")


class CustomerOecdCodeStatsSerializer(MarketplaceCustomerStatsSerializer):
    oecd = serializers.CharField(source="oecd_fos_2007_name")


class CustomerIndustryFlagStatsSerializer(MarketplaceCustomerStatsSerializer):
    is_industry = serializers.CharField(help_text="Industry classification flag")


class OfferingCountryStatsSerializer(serializers.Serializer):
    country = serializers.CharField(
        source="offering__country", help_text="Country code of the offering"
    )
    count = serializers.IntegerField(help_text="Number of offerings in this country")


class BaseServiceProviderStatsSerializer(serializers.Serializer):
    service_provider_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the service provider"
    )
    customer_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the customer"
    )
    customer_name = serializers.CharField(
        read_only=True, help_text="Name of the customer"
    )
    customer_organization_group_uuid = serializers.CharField(
        read_only=True, help_text="UUID of the customer's organization group"
    )
    customer_organization_group_name = serializers.CharField(
        read_only=True, help_text="Name of the customer's organization group"
    )
    count = serializers.IntegerField(read_only=True, help_text="Count value")


class CountUsersOfServiceProvidersSerializer(BaseServiceProviderStatsSerializer):
    pass


class CountProjectsOfServiceProvidersSerializer(BaseServiceProviderStatsSerializer):
    pass


class CountProjectsOfServiceProvidersGroupedByOecdSerializer(
    BaseServiceProviderStatsSerializer
):
    oecd_fos_2007_name = serializers.CharField(read_only=True)


class BaseNestedLimitsSerializer(serializers.Serializer):
    limits = serializers.DictField(
        child=serializers.DictField(
            child=serializers.DecimalField(decimal_places=2, max_digits=20),
        ),
        help_text="Nested dictionary of resource limits by category and component type",
    )


class ProjectsLimitsGroupedByOecdSerializer(BaseNestedLimitsSerializer):
    pass


class ProjectsLimitsGroupedByIndustryFlagSerializer(BaseNestedLimitsSerializer):
    pass


class CountUniqueUsersConnectedWithActiveResourcesOfServiceProviderSerializer(
    serializers.Serializer
):
    customer_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the customer"
    )
    customer_name = serializers.CharField(
        read_only=True, help_text="Name of the customer"
    )
    count_users = serializers.IntegerField(
        read_only=True, help_text="Number of unique users"
    )


class OfferingStatsSerializer(serializers.Serializer):
    count = serializers.IntegerField(help_text="Number of resources for the offering")
    name = serializers.CharField(
        source="offering__name", help_text="Name of the offering"
    )
    uuid = serializers.CharField(
        source="offering__uuid", help_text="UUID of the offering"
    )
    country = serializers.CharField(
        source="offering__country", help_text="Country of the offering"
    )


class MarketplaceProviderCustomerProjectSerializer(
    core_serializers.RestrictedSerializerMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.ModelSerializer,
):
    class Meta:
        model = structure_models.Project
        fields = (
            "uuid",
            "name",
            "description",
            "end_date",
            "resources_count",
            "users_count",
        )

    resources_count = serializers.SerializerMethodField()
    users_count = serializers.SerializerMethodField()

    def get_resources(self, instance):
        service_provider = self.context["service_provider"]
        return catalog_utils.get_service_provider_resources(service_provider).filter(
            project=instance
        )

    def get_resources_count(self, instance) -> int:
        return self.get_resources(instance).count()

    def get_users_count(self, instance) -> int:
        return count_users(instance)


class ProviderProjectSerializer(serializers.ModelSerializer):
    class Meta:
        model = structure_models.Project
        fields = (
            "uuid",
            "name",
            "image",
        )


class ProviderUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = (
            "uuid",
            "full_name",
            "email",
            "image",
        )


class ProjectUserSerializer(serializers.ModelSerializer):
    role = serializers.SerializerMethodField()
    expiration_time = serializers.SerializerMethodField()
    offering_user_username = serializers.SerializerMethodField()
    offering_user_state = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "url",
            "uuid",
            "username",
            "full_name",
            "email",
            "role",
            "expiration_time",
            "offering_user_username",
            "offering_user_state",
        ]
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
        }

    def _get_offering_user(self, user):
        offering_users_map = self.context.get("offering_users_map")
        if offering_users_map is not None:
            return offering_users_map.get(user.id)
        offering = self.context["offering"]
        return models.OfferingUser.objects.filter(user=user, offering=offering).first()

    def _get_permission(self, user):
        permissions_map = self.context.get("permissions_map")
        if permissions_map is not None:
            return permissions_map.get(user.id)
        project = self.context["project"]
        return get_permissions(project, user).select_related("role").first()

    def get_offering_user_username(self, user) -> str | None:
        offering_user = self._get_offering_user(user)
        return offering_user.username if offering_user else None

    def get_role(self, user: User) -> str:
        permission = self._get_permission(user)
        return permission and permission.role.name

    def get_expiration_time(self, user: User) -> datetime.datetime | None:
        permission = self._get_permission(user)
        return permission and permission.expiration_time

    @extend_schema_field(
        serializers.ChoiceField(choices=OfferingUserStates.VALUES, allow_null=True)
    )
    def get_offering_user_state(self, user: User) -> OfferingUserStatesType | None:
        offering_user = self._get_offering_user(user)
        return offering_user.get_state_display() if offering_user else None


class MarketplaceServiceProviderUserSerializer(
    core_serializers.RestrictedSerializerMixin, serializers.ModelSerializer
):
    """
    Serializer for users in the service provider users endpoint.

    Applies GDPR-aware attribute filtering based on the union of exposed
    fields from all offerings of the service provider. If at least one
    offering exposes an attribute, it is shown.
    """

    # Extra serializer fields exposed/hidden together with their parent attribute.
    USER_ATTRIBUTE_EXTRA_FIELDS = {
        "full_name": {"first_name", "last_name"},
    }

    # Map attribute names to serializer field names
    # For User model, field names match attribute names (unlike OfferingUserSerializer)
    USER_ATTRIBUTE_FIELD_MAP = {
        "username": "username",
        "full_name": "full_name",
        "email": "email",
        "phone_number": "phone_number",
        "organization": "organization",
        "job_title": "job_title",
        "affiliations": "affiliations",
        "registration_method": "registration_method",
        "gender": "gender",
        "personal_title": "personal_title",
        "place_of_birth": "place_of_birth",
        "address": "address",
        "country_of_residence": "country_of_residence",
        "nationality": "nationality",
        "nationalities": "nationalities",
        "organization_country": "organization_country",
        "organization_type": "organization_type",
        "organization_registry_code": "organization_registry_code",
        "organization_vat_code": "organization_vat_code",
        "organization_address": "organization_address",
        "eduperson_assurance": "eduperson_assurance",
        "civil_number": "civil_number",
        "birth_date": "birth_date",
        "identity_source": "identity_source",
        "active_isds": "active_isds",
    }

    affiliations = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="Person's affiliation within organization such as student, faculty, staff.",
    )
    nationalities = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="List of all citizenships (ISO 3166-1 alpha-2 codes)",
    )
    eduperson_assurance = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="REFEDS assurance profile URIs from identity provider",
    )
    active_isds = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "List of ISDs that have asserted this user exists. "
            "User is deactivated when this becomes empty."
        ),
    )

    class Meta:
        model = User
        fields = (
            "uuid",
            "username",
            "full_name",
            "first_name",
            "last_name",
            "organization",
            "email",
            "phone_number",
            "projects_count",
            "registration_method",
            "affiliations",
            "is_active",
            # User profile attributes
            "job_title",
            "gender",
            "personal_title",
            "place_of_birth",
            "address",
            "country_of_residence",
            "nationality",
            "nationalities",
            "organization_country",
            "organization_type",
            "organization_registry_code",
            "organization_vat_code",
            "organization_address",
            "eduperson_assurance",
            # Legal and identity attributes
            "civil_number",
            "birth_date",
            "identity_source",
            # Identity Bridge attributes
            "active_isds",
        )

    projects_count = serializers.SerializerMethodField()

    def get_projects_count(self, user) -> int:
        service_provider = self.context["service_provider"]
        projects = catalog_utils.get_service_provider_project_ids(service_provider)
        content_type = ContentType.objects.get_for_model(structure_models.Project)
        return UserRole.objects.filter(
            user=user, object_id__in=projects, content_type=content_type, is_active=True
        ).count()

    # Default attributes when no config exists
    DEFAULT_EXPOSED_ATTRIBUTES = ["username", "full_name", "email"]

    def _get_service_provider_exposed_attributes(self):
        """
        Get the union of exposed attributes across all service provider offerings.

        Uses request-level caching to avoid repeated database queries.
        Returns the least restrictive set of attributes (union) — if any offering
        exposes a field, it is shown.
        """
        # Check if this is schema generation context - return ALL possible attributes
        # so the OpenAPI schema shows the maximum possible response shape
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return list(self.USER_ATTRIBUTE_FIELD_MAP.keys())

        request = self.context.get("request")
        service_provider = self.context.get("service_provider")

        if not service_provider:
            # Fallback to default if no service provider in context
            return (
                config.DEFAULT_OFFERING_USER_ATTRIBUTES
                or self.DEFAULT_EXPOSED_ATTRIBUTES
            )

        cache_key = f"_sp_exposed_attrs_{service_provider.id}"
        if request and hasattr(request, cache_key):
            return getattr(request, cache_key)

        # Get all offerings for this service provider that can have offering users
        offerings = models.Offering.objects.filter(
            customer=service_provider.customer,
            plugin_options__service_provider_can_create_offering_user=True,
        ).prefetch_related("user_attribute_config")

        if not offerings.exists():
            # No offerings, use default
            default_attrs = (
                config.DEFAULT_OFFERING_USER_ATTRIBUTES
                or self.DEFAULT_EXPOSED_ATTRIBUTES
            )
            if request:
                setattr(request, cache_key, default_attrs)
            return default_attrs

        # Pre-fetch the constance default once to avoid N+1 queries
        # when multiple offerings lack a user_attribute_config.
        default_attrs = (
            config.DEFAULT_OFFERING_USER_ATTRIBUTES or self.DEFAULT_EXPOSED_ATTRIBUTES
        )

        # Get union of exposed fields from all offerings
        exposed_sets = []
        for offering in offerings:
            exposed_fields = (
                models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
                    offering, default_attributes=default_attrs
                )
            )
            exposed_sets.append(set(exposed_fields))

        # Union of all sets (least restrictive — if any offering exposes a field, show it)
        if exposed_sets:
            result = set.union(*exposed_sets)
        else:
            result = set()

        result_list = list(result)
        if request:
            setattr(request, cache_key, result_list)
        return result_list

    def get_fields(self):
        fields = super().get_fields()

        try:
            request = self.context["request"]
            user = request.user
        except (KeyError, AttributeError):
            return fields

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        # Remove is_active for non-staff/non-support users
        if (
            user.is_authenticated
            and "is_active" in fields
            and not user.is_staff
            and not user.is_support
        ):
            del fields["is_active"]

        # Apply GDPR-aware attribute filtering
        exposed_attributes = self._get_service_provider_exposed_attributes()

        # Get serializer field names that should be exposed
        exposed_serializer_fields = {
            self.USER_ATTRIBUTE_FIELD_MAP[attr]
            for attr in exposed_attributes
            if attr in self.USER_ATTRIBUTE_FIELD_MAP
        }
        # Include extra fields linked to exposed attributes
        for attr in exposed_attributes:
            extra = self.USER_ATTRIBUTE_EXTRA_FIELDS.get(attr)
            if extra:
                exposed_serializer_fields.update(extra)

        # Remove user attribute fields that are not exposed
        all_user_attribute_fields = set(self.USER_ATTRIBUTE_FIELD_MAP.values())
        for extra in self.USER_ATTRIBUTE_EXTRA_FIELDS.values():
            all_user_attribute_fields.update(extra)
        fields_to_remove = all_user_attribute_fields - exposed_serializer_fields

        for field_name in fields_to_remove:
            if field_name in fields:
                del fields[field_name]

        return fields


class ProviderOfferingCustomerSerializer(
    core_serializers.RestrictedSerializerMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.ModelSerializer,
):
    class Meta:
        model = structure_models.Customer
        fields = (
            "uuid",
            "name",
            "slug",
            "abbreviation",
            "phone_number",
            "email",
        )


class MarketplaceProviderCustomerSerializer(ProviderOfferingCustomerSerializer):
    class Meta:
        model = structure_models.Customer
        fields = ProviderOfferingCustomerSerializer.Meta.fields + (
            "uuid",
            "name",
            "slug",
            "abbreviation",
            "phone_number",
            "email",
            "projects_count",
            "users_count",
            "projects",
            "users",
        )

    projects_count = serializers.SerializerMethodField()
    users_count = serializers.SerializerMethodField()
    projects = serializers.SerializerMethodField()
    users = serializers.SerializerMethodField()

    def get_resources(self, customer):
        service_provider = self.context["service_provider"]
        return get_service_provider_resources(service_provider).filter(
            project__customer=customer
        )

    def get_users_qs(self, customer):
        service_provider = self.context["service_provider"]
        user = self.context["view"].request.user
        ids = get_service_provider_user_ids(user, service_provider, customer)

        queryset = User.objects.filter(id__in=ids)
        if config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
            # Only users with active consent for ToS-required offerings or use offerings that don't require ToS
            queryset = queryset.filter(
                Q(
                    offering_consents__offering__customer=service_provider.customer,
                    offering_consents__offering__plugin_options__service_provider_can_create_offering_user=True,
                    offering_consents__offering__terms_of_service_configs__is_active=True,
                    offering_consents__revocation_date__isnull=True,
                )
                | Q(
                    id__in=models.OfferingUser.objects.filter(
                        offering__customer=service_provider.customer,
                        offering__plugin_options__service_provider_can_create_offering_user=True,
                        offering__terms_of_service_configs__isnull=True,
                    ).values_list("user_id", flat=True)
                )
            )

        return queryset.distinct()

    def get_projects_count(self, customer) -> int:
        return (
            self.get_resources(customer)
            .order_by()
            .values_list("project_id")
            .distinct()
            .count()
        )

    def get_users_count(self, customer) -> int:
        return self.get_users_qs(customer).count()

    @extend_schema_field(ProviderProjectSerializer(many=True))
    def get_projects(self, customer):
        resources = self.get_resources(customer)
        projects = structure_models.Project.available_objects.filter(
            id__in=resources.values_list("project_id")
        )[:5]
        serializer = ProviderProjectSerializer(
            instance=projects, many=True, context=self.context
        )
        return serializer.data

    @extend_schema_field(ProviderUserSerializer(many=True))
    def get_users(self, customer):
        users = self.get_users_qs(customer)[:5]
        serializer = ProviderUserSerializer(
            instance=users, many=True, context=self.context
        )
        return serializer.data


class ProviderOfferingSerializer(
    core_serializers.SlugSerializerMixin,
    core_serializers.RestrictedSerializerMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.ModelSerializer,
):
    customer_uuid = serializers.UUIDField(read_only=True, source="customer.uuid")

    class Meta:
        model = models.Offering
        fields = (
            "uuid",
            "customer_uuid",
            "name",
            "slug",
            "category_title",
            "type",
            "state",
            "resources_count",
            "components",
            "plans",
            "options",
            "resource_options",
            "secret_options",
            "thumbnail",
            "offering_group_uuid",
            "offering_group_title",
            "service_provider_can_create_offering_user",
        )

    category_title = serializers.ReadOnlyField(source="category.title")
    resources_count = serializers.SerializerMethodField()
    state = serializers.SerializerMethodField()
    service_provider_can_create_offering_user = serializers.SerializerMethodField()

    @extend_schema_field(serializers.BooleanField())
    def get_service_provider_can_create_offering_user(
        self, offering: models.Offering
    ) -> bool:
        return bool(
            (offering.plugin_options or {}).get(
                "service_provider_can_create_offering_user"
            )
        )

    components = OfferingComponentSerializer(required=False, many=True)
    plans = BaseProviderPlanSerializer(many=True, required=False)
    secret_options = MergedSecretOptionsField(read_only=True)
    offering_group_uuid = serializers.UUIDField(
        read_only=True, source="offering_group.uuid", allow_null=True
    )
    offering_group_title = serializers.CharField(
        read_only=True, source="offering_group.title", allow_null=True
    )

    def get_state(
        self, offering: models.Offering
    ) -> Literal["Draft", "Active", "Paused", "Archived", "Unavailable"]:
        return offering.get_state_display()

    def get_resources(self, offering: models.Offering):
        return models.Resource.objects.filter(offering=offering).exclude(
            state=ResourceStates.TERMINATED
        )

    def get_resources_count(self, offering: models.Offering) -> int:
        return self.get_resources(offering).count()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Decided per offering: a page is rendered by a single child
        # serializer, so a decision taken once would apply whichever offering
        # sorted first to every other row.
        if "secret_options" in data and not self.can_see_secret_options(instance):
            del data["secret_options"]
        return data

    def can_see_secret_options(self, offering: models.Offering) -> bool:
        request = self.context.get("request")
        return bool(request) and permissions.can_see_secret_options(request, offering)


class MoveOfferingSerializer(serializers.Serializer):
    customer = serializers.HyperlinkedRelatedField(
        queryset=structure_models.Customer.objects.all(),
        view_name="customer-detail",
        lookup_field="uuid",
        help_text="Target customer URL with service provider profile where the offering should be moved",
    )
    preserve_permissions = serializers.BooleanField(
        required=True,
        help_text="Whether to preserve existing permissions when moving the offering",
    )

    def validate(self, attrs):
        customer = attrs.get("customer")
        if not models.ServiceProvider.objects.filter(customer=customer).exists():
            raise serializers.ValidationError(
                {"customer": _("Customer must have a service provider profile.")}
            )

        return attrs


class StateTransitionErrorSerializer(serializers.Serializer):
    detail = serializers.CharField(
        help_text=_("Error message to be displayed to the user")
    )


class DetailResponseSerializer(serializers.Serializer):
    """A plain ``{"detail": "..."}`` body.

    Declared on non-2xx responses (e.g. 409/429) so the generated SDK
    clients treat them as known outcomes instead of raising
    ``UnexpectedStatus``.
    """

    detail = serializers.CharField(read_only=True)


class ServiceProviderRevenues(serializers.Serializer):
    total = serializers.FloatField(read_only=True, help_text="Total revenue amount")
    year = serializers.IntegerField(
        read_only=True, source="invoice__year", help_text="Invoice year"
    )
    month = serializers.IntegerField(
        read_only=True, source="invoice__month", help_text="Invoice month"
    )


class AttributeOptionItemSerializer(serializers.ModelSerializer):
    """An option written together with its attribute.

    Options are matched by key: a known key updates the option's title, an
    unknown or missing key creates one, and an existing option left out of the
    list is deleted.
    """

    is_default = serializers.SerializerMethodField()

    class Meta:
        model = models.AttributeOption
        fields = ("uuid", "key", "title", "is_default")
        read_only_fields = ("uuid",)
        extra_kwargs = {"key": {"required": False}}

    def get_is_default(self, obj) -> bool:
        return is_default_option(obj.attribute.default, obj.key)


class AttributeSerializer(serializers.HyperlinkedModelSerializer):
    section_title = serializers.ReadOnlyField(source="section.title")
    options = AttributeOptionItemSerializer(many=True, required=False)

    class Meta:
        model = models.Attribute
        fields = (
            "url",
            "uuid",
            "key",
            "created",
            "title",
            "section",
            "section_title",
            "type",
            "required",
            "default",
            "options",
        )
        extra_kwargs = dict(
            section={
                "lookup_field": "key",
                "view_name": "marketplace-section-detail",
            },
            url={
                "lookup_field": "uuid",
                "view_name": "marketplace-attribute-detail",
            },
        )
        read_only_fields = ["created"]

    def validate(self, attrs):
        reject_key_change(self, attrs)
        instance = self.instance
        attribute_type = attrs.get("type", instance and instance.type)

        options = attrs.get("options")
        if options is not None:
            if options and attribute_type not in OPTION_ATTRIBUTE_TYPES:
                raise serializers.ValidationError(
                    {
                        "options": _(
                            "Options can only be added to attributes of type choice or list."
                        )
                    }
                )
            keys = [option["key"] for option in options if option.get("key")]
            if len(keys) != len(set(keys)):
                raise serializers.ValidationError(
                    {"options": _("Option keys must be unique.")}
                )
            option_keys = keys
        elif instance is not None and attribute_type in OPTION_ATTRIBUTE_TYPES:
            option_keys = list(instance.options.values_list("key", flat=True))
        else:
            option_keys = []

        validator = attribute_types.get_attribute_type(attribute_type)
        if "default" in attrs:
            # A default the client sends must fit the type and options.
            default = attrs["default"]
            if default is not None and validator:
                try:
                    validator.validate(default, option_keys)
                except ValidationError as e:
                    raise serializers.ValidationError({"default": e.messages})
        elif instance is not None and instance.default is not None and validator:
            # A stored default that a change of type or options no longer
            # fits is dropped rather than failing a request that never sent
            # one; unrelated edits leave it alone, even if it is already stale.
            if "type" in attrs or options is not None:
                try:
                    validator.validate(instance.default, option_keys)
                except ValidationError:
                    attrs["default"] = None
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        options = validated_data.pop("options", None)
        if validated_data.get("key"):
            attribute = super().create(validated_data)
        else:
            section = validated_data["section"]
            attribute = create_with_generated_key(
                super().create,
                validated_data,
                lambda taken: make_unique_key(
                    models.Attribute,
                    f"{section.key}_{validated_data['title']}",
                    fallback=f"{section.key}_attribute",
                    taken=taken,
                ),
            )
        if options:
            self._sync_options(attribute, options)
        return attribute

    @transaction.atomic
    def update(self, instance, validated_data):
        # Serialises concurrent edits of one attribute, so two option syncs
        # cannot generate the same option key.
        models.Attribute.objects.select_for_update().filter(pk=instance.pk).first()
        options = validated_data.pop("options", None)
        attribute = super().update(instance, validated_data)
        if attribute.type not in OPTION_ATTRIBUTE_TYPES:
            # Options of a type that no longer takes them would only linger
            # and resurface if the type is switched back.
            attribute.options.all().delete()
        elif options is not None:
            self._sync_options(attribute, options)
        return attribute

    @staticmethod
    def _sync_options(attribute, options):
        existing = {option.key: option for option in attribute.options.all()}
        # Keys named in the request are reserved up front, so an option whose
        # key is generated cannot take one that a later item asks for.
        kept = {item["key"] for item in options if item.get("key")}
        for item in options:
            key = item.get("key")
            option = existing.get(key) if key else None
            if option:
                if option.title != item["title"]:
                    option.title = item["title"]
                    option.save(update_fields=["title"])
            else:
                key = key or make_unique_key(
                    models.AttributeOption,
                    item["title"],
                    fallback="option",
                    taken=kept,
                    attribute=attribute,
                )
                models.AttributeOption.objects.create(
                    attribute=attribute, key=key, title=item["title"]
                )
            kept.add(key)
        attribute.options.exclude(key__in=kept).delete()


class AttributeCreateSerializer(AttributeSerializer):
    """Create-only: the key may be left out and is then generated.

    A separate class keeps ``key`` required in the response schema, which
    every client reads, while only the create request may omit it.
    """

    class Meta(AttributeSerializer.Meta):
        extra_kwargs = dict(
            AttributeSerializer.Meta.extra_kwargs, key={"required": False}
        )


class AttributeOptionSerializer(serializers.HyperlinkedModelSerializer):
    attribute_title = serializers.ReadOnlyField(source="attribute.title")
    is_default = serializers.SerializerMethodField()

    class Meta:
        model = models.AttributeOption
        fields = (
            "url",
            "uuid",
            "id",
            "key",
            "title",
            "attribute",
            "attribute_title",
            "is_default",
        )
        extra_kwargs = dict(
            attribute={
                "lookup_field": "uuid",
                "view_name": "marketplace-attribute-detail",
            },
            url={
                "lookup_field": "uuid",
                "view_name": "marketplace-attribute-option-detail",
            },
        )

    def get_is_default(self, obj) -> bool:
        """Return True if this option is the default for its attribute."""
        return is_default_option(obj.attribute.default, obj.key)

    def validate_attribute(self, value):
        if value.type not in OPTION_ATTRIBUTE_TYPES:
            raise serializers.ValidationError(
                _("Options can only be added to attributes of type choice or list.")
            )
        return value

    def validate(self, attrs):
        reject_key_change(self, attrs)
        return super().validate(attrs)


class SectionSerializer(serializers.HyperlinkedModelSerializer):
    category_title = serializers.ReadOnlyField(source="category.title")

    class Meta:
        model = models.Section
        fields = (
            "url",
            "key",
            "created",
            "title",
            "category",
            "category_title",
            "is_standalone",
        )
        extra_kwargs = dict(
            category={
                "lookup_field": "uuid",
                "view_name": "marketplace-category-detail",
            },
            url={
                "lookup_field": "key",
                "view_name": "marketplace-section-detail",
            },
        )
        read_only_fields = ["created"]

    def validate(self, attrs):
        reject_key_change(self, attrs)
        return attrs


class SectionCreateSerializer(SectionSerializer):
    """Create-only: the key may be left out and is then generated.

    A separate class keeps ``key`` required in the response schema, which
    every client reads, while only the create request may omit it.
    """

    class Meta(SectionSerializer.Meta):
        extra_kwargs = dict(
            SectionSerializer.Meta.extra_kwargs, key={"required": False}
        )

    def create(self, validated_data):
        if validated_data.get("key"):
            return super().create(validated_data)
        category = validated_data["category"]
        return create_with_generated_key(
            super().create,
            validated_data,
            lambda taken: make_unique_key(
                models.Section,
                f"{category.title}_{validated_data['title']}",
                fallback=f"section_{category.uuid.hex[:8]}",
                taken=taken,
            ),
        )


class PluginComponentSerializer(serializers.Serializer):
    type = serializers.CharField(help_text="Type identifier of the component")
    name = serializers.CharField(help_text="Display name of the component")
    measured_unit = serializers.CharField(
        help_text="Unit of measurement for the component"
    )
    billing_type = serializers.ChoiceField(
        choices=BillingTypes.CHOICES, help_text="Billing type for the component"
    )


class PluginOfferingTypeSerializer(serializers.Serializer):
    offering_type = serializers.CharField()
    components = PluginComponentSerializer(many=True)
    available_limits = serializers.ListField(child=serializers.CharField())


class ServiceProviderStatisticsSerializer(serializers.Serializer):
    active_campaigns = serializers.IntegerField(
        read_only=True, help_text="Number of active campaigns"
    )
    current_customers = serializers.IntegerField(
        read_only=True, help_text="Number of current customers"
    )
    customers_number_change = serializers.IntegerField(
        read_only=True, help_text="Change in number of customers"
    )
    active_resources = serializers.IntegerField(
        read_only=True, help_text="Number of active resources"
    )
    resources_number_change = serializers.IntegerField(
        read_only=True, help_text="Change in number of resources"
    )
    active_and_paused_offerings = serializers.IntegerField(
        read_only=True, help_text="Number of active and paused offerings"
    )
    unresolved_tickets = serializers.IntegerField(
        read_only=True, help_text="Number of unresolved support tickets"
    )
    pending_orders = serializers.IntegerField(
        read_only=True, help_text="Number of pending orders"
    )
    erred_resources = serializers.IntegerField(
        read_only=True, help_text="Number of resources in error state"
    )


class NameUUIDSerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True, help_text="Name of the entity")
    uuid = serializers.UUIDField(read_only=True, help_text="UUID of the entity")


class DetailStateSerializer(serializers.Serializer):
    detail = serializers.CharField(read_only=True)
    state = serializers.CharField(read_only=True)


class OfferingDependentSerializer(serializers.Serializer):
    summary = serializers.CharField(read_only=True)
    blocks = serializers.BooleanField(
        read_only=True, help_text="The change is refused, except for staff."
    )
    blocks_staff = serializers.BooleanField(
        read_only=True, help_text="The change is refused for staff too."
    )


class RemoveOfferingComponentSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(help_text="UUID of the component to remove")


class CustomerMemberCountSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(read_only=True, help_text="UUID of the customer")
    name = serializers.CharField(read_only=True, help_text="Name of the customer")
    abbreviation = serializers.CharField(
        read_only=True, help_text="Abbreviation of the customer"
    )
    count = serializers.IntegerField(read_only=True, help_text="Number of members")
    has_resources = serializers.BooleanField(
        read_only=True, help_text="Whether the customer has resources"
    )


class OfferingReferenceSerializer(serializers.Serializer):
    offering_name = serializers.CharField(
        read_only=True, help_text="Name of the offering"
    )
    offering_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the offering"
    )


class OfferingGroupsSerializer(serializers.Serializer):
    customer_name = serializers.CharField(read_only=True)
    customer_uuid = serializers.CharField(read_only=True)
    offerings = OfferingReferenceSerializer(many=True, read_only=True)


class UserOfferingConsentSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.ModelSerializer,
):
    user_uuid = serializers.UUIDField(read_only=True, source="user.uuid")
    offering_uuid = serializers.UUIDField(read_only=True, source="offering.uuid")
    offering_name = serializers.ReadOnlyField(source="offering.name")
    offering_slug = serializers.ReadOnlyField(source="offering.slug")
    offering_url = serializers.HyperlinkedRelatedField(
        source="offering",
        lookup_field="uuid",
        view_name="marketplace-provider-offering-detail",
        read_only=True,
    )
    user_username = serializers.ReadOnlyField(source="user.username")
    user_full_name = serializers.ReadOnlyField(source="user.full_name")
    user_email = serializers.ReadOnlyField(source="user.email")

    has_consent = serializers.SerializerMethodField()
    requires_reconsent = serializers.SerializerMethodField()
    collected_attributes = serializers.SerializerMethodField(
        help_text="List of user attributes that will be shared with service provider"
    )

    class Meta:
        model = models.UserOfferingConsent
        fields = (
            "uuid",
            "user_uuid",
            "offering_uuid",
            "agreement_date",
            "version",
            "revocation_date",
            "created",
            "user_username",
            "user_full_name",
            "user_email",
            "offering_name",
            "offering_slug",
            "offering_url",
            "modified",
            "has_consent",
            "requires_reconsent",
            "collected_attributes",
        )
        read_only_fields = ("agreement_date", "revocation_date", "created", "modified")

    def get_collected_attributes(self, obj) -> list[str]:
        """Return list of user attributes that will be collected for this offering."""
        return models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
            obj.offering
        )

    def get_has_consent(self, obj) -> bool:
        return obj.revocation_date is None

    def get_requires_reconsent(self, obj) -> bool:
        if obj.revocation_date is not None:
            return False

        offering = obj.offering
        if (
            hasattr(offering, "_prefetched_objects_cache")
            and "terms_of_service_configs" in offering._prefetched_objects_cache
        ):
            active_tos = next(
                (
                    tos
                    for tos in offering.terms_of_service_configs.all()
                    if tos.is_active
                ),
                None,
            )
        else:
            active_tos = offering.terms_of_service_configs.filter(
                is_active=True
            ).first()
        if not active_tos or not active_tos.requires_reconsent:
            return False
        return active_tos.version != obj.version


class UserConsentInfoSerializer(serializers.Serializer):
    """Serializer for user consent information in Terms of Service responses."""

    uuid = serializers.UUIDField(read_only=True)
    version = serializers.CharField(read_only=True)
    agreement_date = serializers.DateTimeField(read_only=True)
    is_revoked = serializers.BooleanField(read_only=True)


# Whom UserOfferingConsentCreateSerializer.create records a consent for.
CONSENT_CREATE_ACCESS = access.owned(
    "A consent of the caller's own, to the offering named in the request."
)


class UserOfferingConsentCreateSerializer(serializers.Serializer):
    offering = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Offering.objects.all(),
        required=True,
    )

    def validate(self, attrs):
        offering = attrs["offering"]
        request = self.context.get("request")
        user = request.user if request else None

        if not offering.has_terms_of_service():
            raise serializers.ValidationError(
                "This offering does not have Terms of Service."
            )

        active_tos = offering.terms_of_service_configs.filter(is_active=True).first()
        if not active_tos:
            raise serializers.ValidationError(
                "This offering does not have active Terms of Service."
            )

        if user:
            existing_consent = models.UserOfferingConsent.objects.filter(
                user=user,
                offering=offering,
                revocation_date__isnull=True,
            ).first()

            if existing_consent:
                if existing_consent.version == active_tos.version:
                    raise serializers.ValidationError(
                        "You have already consented to the current Terms of Service for this offering."
                    )

        return attrs

    def create(self, validated_data):
        request = self.context.get("request")
        user = request.user
        offering = validated_data["offering"]

        active_tos = offering.terms_of_service_configs.filter(is_active=True).first()

        consent, created = models.UserOfferingConsent.objects.get_or_create(
            user=user,
            offering=offering,
            defaults={
                "version": active_tos.version or "",
            },
        )

        # If consent already existed (even if revoked), update it
        if not created:
            consent.version = active_tos.version or ""
            consent.revocation_date = None
            consent.save()

        return consent


class OfferingTermsOfServiceSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.ModelSerializer,
):
    """Serializer for Terms of Service configurations."""

    offering_uuid = serializers.UUIDField(read_only=True, source="offering.uuid")
    offering_name = serializers.CharField(read_only=True, source="offering.name")
    user_consent = serializers.SerializerMethodField()
    has_user_consent = serializers.SerializerMethodField()

    class Meta:
        model = models.OfferingTermsOfService
        fields = (
            "uuid",
            "offering_uuid",
            "offering_name",
            "terms_of_service",
            "terms_of_service_link",
            "version",
            "is_active",
            "requires_reconsent",
            "grace_period_days",
            "user_consent",
            "has_user_consent",
            "created",
            "modified",
        )
        read_only_fields = ("created", "modified")
        protected_fields = (
            "version",
            "requires_reconsent",
        )

    def update(self, instance, validated_data):
        previous = None
        if validated_data.get("is_active") and not instance.is_active:
            previous = catalog_utils.deactivate_active_terms_of_service(
                instance.offering, exclude=instance
            )
        instance = super().update(instance, validated_data)
        if previous is not None:
            catalog_utils.log_terms_of_service_replaced(previous, instance)
        return instance

    @extend_schema_field(UserConsentInfoSerializer(allow_null=True))
    def get_user_consent(self, obj):
        request = self.context.get("request")
        if not request or not request.user:
            return None
        user = request.user
        offering = obj.offering
        consent = models.UserOfferingConsent.objects.filter(
            user=user, offering=offering, revocation_date__isnull=True
        ).first()
        if not consent:
            return None
        return {
            "uuid": consent.uuid,
            "version": consent.version,
            "agreement_date": consent.agreement_date,
            "is_revoked": consent.is_revoked,
        }

    @extend_schema_field(serializers.BooleanField())
    def get_has_user_consent(self, obj):
        """
        Check if user has valid consent for this specific ToS version.

        If requires_reconsent=True, only returns True if consent version matches
        this ToS version. Otherwise, returns True if any active consent exists.
        """
        request = self.context.get("request")
        if not request or not request.user:
            return False

        user = request.user
        offering = obj.offering

        consent = models.UserOfferingConsent.objects.filter(
            user=user, offering=offering, revocation_date__isnull=True
        ).first()

        if not consent:
            return False

        if obj.requires_reconsent:
            return consent.version == obj.version

        return True


class OfferingTermsOfServiceCreateSerializer(
    core_serializers.ConditionalUniqueValidatedInSerializerMixin,
    serializers.ModelSerializer,
):
    """Serializer for creating Terms of Service configurations."""

    offering = serializers.HyperlinkedRelatedField(
        queryset=models.Offering.objects.all(),
        view_name="marketplace-provider-offering-detail",
        lookup_field="uuid",
        required=True,
    )

    class Meta:
        model = models.OfferingTermsOfService
        fields = (
            "offering",
            "terms_of_service",
            "terms_of_service_link",
            "version",
            "is_active",
            "requires_reconsent",
            "grace_period_days",
        )

    def validate(self, attrs):
        offering = attrs["offering"]
        request = self.context.get("request")

        if request:
            has_offering_permission = has_permission(
                request, PermissionEnum.UPDATE_OFFERING, offering
            )
            has_customer_permission = has_permission(
                request, PermissionEnum.UPDATE_OFFERING, offering.customer
            )
            has_service_provider_permission = has_permission(
                request,
                PermissionEnum.UPDATE_OFFERING,
                offering.customer.serviceprovider,
            )

            if not any(
                [
                    has_offering_permission,
                    has_customer_permission,
                    has_service_provider_permission,
                ]
            ):
                raise PermissionDenied(
                    "You don't have permission to manage Terms of Service for this offering."
                )

        return attrs

    def create(self, validated_data):
        previous = None
        if validated_data.get("is_active"):
            previous = catalog_utils.deactivate_active_terms_of_service(
                validated_data["offering"]
            )
        instance = super().create(validated_data)
        if previous is not None:
            catalog_utils.log_terms_of_service_replaced(previous, instance)
        return instance


class OfferingTermsOfServiceUpdateSerializer(serializers.Serializer):
    """Serializer for updating Terms of Service for an offering."""

    terms_of_service = core_serializers.HTMLCleanField(required=False, allow_blank=True)
    terms_of_service_link = serializers.URLField(required=False, allow_blank=True)
    version = serializers.CharField(max_length=50, required=False, allow_blank=True)
    requires_reconsent = serializers.BooleanField(required=False, default=False)


class UserAttributeConfigBaseSerializer(serializers.ModelSerializer):
    """Base serializer exposing the full set of expose_* toggles plus computed
    fields. Subclasses provide the model and any scope-specific fields (e.g.
    offering uuid/name)."""

    exposed_fields = serializers.SerializerMethodField()
    is_default = serializers.SerializerMethodField()

    class Meta:
        fields = (
            "uuid",
            "created",
            "modified",
            # Personal data toggles
            "expose_full_name",
            "expose_email",
            "expose_username",
            "expose_registration_method",
            "expose_organization",
            "expose_organization_country",
            "expose_organization_type",
            "expose_organization_registry_code",
            "expose_organization_vat_code",
            "expose_organization_address",
            "expose_affiliations",
            "expose_phone_number",
            "expose_job_title",
            "expose_gender",
            "expose_personal_title",
            "expose_place_of_birth",
            "expose_address",
            "expose_country_of_residence",
            "expose_nationality",
            "expose_nationalities",
            "expose_eduperson_assurance",
            "expose_identity_source",
            "expose_civil_number",
            "expose_birth_date",
            "expose_active_isds",
            "expose_uid_number",
            "expose_primary_gid",
            # Computed
            "exposed_fields",
            "is_default",
        )
        read_only_fields = ("uuid", "created", "modified")

    def get_exposed_fields(self, obj) -> list[str]:
        if obj.pk is None:
            return type(obj).get_default_exposed_fields()
        return obj.get_exposed_fields()

    def get_is_default(self, obj) -> bool:
        """Return True if this is a default (unsaved) config."""
        return obj.pk is None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.pk is None:
            # Synthesised default: override every expose_* boolean from the
            # Constance-driven seed so the API reflects what reviewers/providers
            # actually see in the absence of a persisted row.
            seed = type(instance).get_default_exposure_flags()
            for key, value in seed.items():
                if key in data:
                    data[key] = value
        return data

    def create(self, validated_data):
        # Seed every expose_* from Constance, then apply client overrides on top,
        # so partial PATCHes don't silently inherit model-level `default=True`.
        seed = self.Meta.model.get_default_exposure_flags()
        merged = {**seed, **validated_data}
        return super().create(merged)


class OfferingUserAttributeConfigSerializer(UserAttributeConfigBaseSerializer):
    """
    Serializer for configuring which user attributes an offering exposes.
    Supports GDPR compliance by declaring personal data processing.

    Used as a nested action under ProviderOfferingViewSet.
    """

    offering = serializers.SlugRelatedField(
        queryset=models.Offering.objects.all(),
        slug_field="uuid",
        write_only=True,
        required=False,
    )
    offering_uuid = serializers.ReadOnlyField(source="offering.uuid")
    offering_name = serializers.ReadOnlyField(source="offering.name")

    class Meta(UserAttributeConfigBaseSerializer.Meta):
        model = models.OfferingUserAttributeConfig
        fields = UserAttributeConfigBaseSerializer.Meta.fields + (
            "offering",
            "offering_uuid",
            "offering_name",
        )
        read_only_fields = UserAttributeConfigBaseSerializer.Meta.read_only_fields + (
            "offering_uuid",
            "offering_name",
        )


class VersionAdoptionSerializer(serializers.Serializer):
    """Serializer for version adoption statistics."""

    version = serializers.CharField(read_only=True, help_text="Version identifier")
    users_count = serializers.IntegerField(
        read_only=True, help_text="Number of users on this version"
    )


class TimeSeriesToSDataSerializer(serializers.Serializer):
    date = serializers.DateField(read_only=True, help_text="Date of the data point")
    count = serializers.IntegerField(read_only=True, help_text="Count for the date")


class ToSConsentDashboardSerializer(serializers.Serializer):
    """Serializer for Terms of Service consent dashboard statistics."""

    active_users_count = serializers.IntegerField(
        read_only=True, help_text="Number of active users"
    )
    total_users_count = serializers.IntegerField(
        read_only=True, help_text="Total number of users"
    )
    active_users_percentage = serializers.FloatField(
        read_only=True, help_text="Percentage of active users"
    )

    accepted_consents_count = serializers.IntegerField(
        read_only=True, help_text="Number of accepted consents"
    )
    revoked_consents_count = serializers.IntegerField(
        read_only=True, help_text="Number of revoked consents"
    )
    total_consents_count = serializers.IntegerField(
        read_only=True, help_text="Total number of consents"
    )

    revoked_consents_over_time = serializers.ListField(
        child=TimeSeriesToSDataSerializer(), read_only=True
    )

    tos_version_adoption = serializers.ListField(
        child=VersionAdoptionSerializer(), read_only=True
    )
    active_users_over_time = serializers.ListField(
        child=TimeSeriesToSDataSerializer(), read_only=True
    )
    accepted_consents_over_time = serializers.ListField(
        child=TimeSeriesToSDataSerializer(), read_only=True
    )


class OfferingExportParametersSerializer(serializers.Serializer):
    """
    Serializer to configure offering export parameters.

    Controls which attributes and related entities to include in the export.
    """

    include_components = serializers.BooleanField(
        default=True, help_text="Include offering components in export"
    )
    include_plans = serializers.BooleanField(
        default=True, help_text="Include offering plans in export"
    )
    include_screenshots = serializers.BooleanField(
        default=True, help_text="Include offering screenshots in export"
    )
    include_files = serializers.BooleanField(
        default=True, help_text="Include offering files in export"
    )
    include_endpoints = serializers.BooleanField(
        default=True, help_text="Include offering access endpoints in export"
    )
    include_organization_groups = serializers.BooleanField(
        default=True, help_text="Include organization groups associations in export"
    )
    include_terms_of_service = serializers.BooleanField(
        default=True, help_text="Include terms of service configurations in export"
    )
    include_plugin_options = serializers.BooleanField(
        default=True, help_text="Include plugin options in export"
    )
    include_secret_options = serializers.BooleanField(
        default=False,
        help_text="Include secret options in export (WARNING: sensitive data)",
    )
    include_attributes = serializers.BooleanField(
        default=True, help_text="Include offering attributes in export"
    )
    include_options = serializers.BooleanField(
        default=True, help_text="Include offering options in export"
    )
    include_resource_options = serializers.BooleanField(
        default=True, help_text="Include resource options in export"
    )


class ExportOfferingDataSerializer(serializers.Serializer):
    """Serializer for core offering data in export."""

    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    full_description = serializers.CharField(allow_blank=True)
    vendor_details = serializers.CharField(allow_blank=True)
    getting_started = serializers.CharField(allow_blank=True)
    integration_guide = serializers.CharField(allow_blank=True)
    type = serializers.CharField()
    shared = serializers.BooleanField()
    billable = serializers.BooleanField()
    state = serializers.CharField()
    category_name = serializers.CharField(allow_null=True)
    country = serializers.CharField(allow_blank=True)
    latitude = serializers.FloatField(allow_null=True)
    longitude = serializers.FloatField(allow_null=True)
    access_url = serializers.URLField(allow_blank=True)
    paused_reason = serializers.CharField(allow_blank=True)
    attributes = serializers.JSONField(required=False)
    options = serializers.JSONField(required=False)


class ExportComponentDataSerializer(serializers.Serializer):
    """Serializer for component data in export."""

    type = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    billing_type = serializers.CharField()
    measured_unit = serializers.CharField()
    unit_factor = serializers.FloatField(allow_null=True)
    limit_period = serializers.CharField(allow_null=True, allow_blank=True)
    limit_amount = serializers.IntegerField(allow_null=True)
    limit_increase_only = serializers.BooleanField()
    article_code = serializers.CharField(allow_blank=True)
    backend_id = serializers.CharField(allow_blank=True)
    min_value = serializers.FloatField(allow_null=True, required=False)
    max_value = serializers.FloatField(allow_null=True, required=False)
    max_available_limit = serializers.FloatField(allow_null=True, required=False)
    default_limit = serializers.FloatField(allow_null=True, required=False)
    spending_limit_periods = serializers.JSONField(
        required=False,
        help_text=(
            "Periods customers can set spending limits for, each with an "
            "optional default and maximum."
        ),
    )


class ExportPlanComponentDataSerializer(serializers.Serializer):
    """Serializer for plan component data in export."""

    component_type = serializers.CharField(allow_null=True)
    amount = serializers.IntegerField()
    price = serializers.FloatField()
    future_price = serializers.FloatField(allow_null=True)


class ExportPlanDataSerializer(serializers.Serializer):
    """Serializer for plan data in export."""

    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    unit_price = serializers.FloatField()
    unit = serializers.CharField()
    archived = serializers.BooleanField()
    max_amount = serializers.IntegerField(allow_null=True)
    article_code = serializers.CharField(allow_blank=True)
    backend_id = serializers.CharField(allow_blank=True)
    billing_mode = serializers.ChoiceField(
        choices=BillingModes.CHOICES, default=BillingModes.INHERIT
    )
    components = ExportPlanComponentDataSerializer(many=True)


class ExportScreenshotDataSerializer(serializers.Serializer):
    """Serializer for screenshot data in export."""

    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    image_content = serializers.CharField(allow_blank=True)
    image_filename = serializers.CharField(allow_blank=True)
    content_type = serializers.CharField(allow_blank=True)


class ExportFileDataSerializer(serializers.Serializer):
    """Serializer for file data in export."""

    name = serializers.CharField()
    file_content = serializers.CharField(allow_blank=True)
    filename = serializers.CharField(allow_blank=True)
    content_type = serializers.CharField(allow_blank=True)


class ExportEndpointDataSerializer(serializers.Serializer):
    """Serializer for endpoint data in export."""

    name = serializers.CharField()
    url = serializers.URLField()


class ExportOrganizationGroupDataSerializer(serializers.Serializer):
    """Serializer for organization group data in export."""

    name = serializers.CharField()
    parent_name = serializers.CharField(allow_null=True)


class ExportTermsOfServiceDataSerializer(serializers.Serializer):
    """Serializer for terms of service data in export."""

    terms_of_service = serializers.CharField(allow_blank=True)
    terms_of_service_link = serializers.URLField(allow_blank=True)
    version = serializers.CharField(allow_blank=True)
    is_active = serializers.BooleanField()
    requires_reconsent = serializers.BooleanField()
    grace_period_days = serializers.IntegerField(allow_null=True)


class OfferingExportDataSerializer(serializers.Serializer):
    """Complete serializer for offering export data structure."""

    offering = ExportOfferingDataSerializer()
    components = ExportComponentDataSerializer(many=True, required=False)
    plans = ExportPlanDataSerializer(many=True, required=False)
    screenshots = ExportScreenshotDataSerializer(many=True, required=False)
    files = ExportFileDataSerializer(many=True, required=False)
    endpoints = ExportEndpointDataSerializer(many=True, required=False)
    organization_groups = ExportOrganizationGroupDataSerializer(
        many=True, required=False
    )
    terms_of_service = ExportTermsOfServiceDataSerializer(many=True, required=False)
    plugin_options = serializers.JSONField(required=False)
    secret_options = serializers.JSONField(required=False)
    resource_options = serializers.JSONField(required=False)
    agent_configuration = site_agent_configuration.AgentConfigurationSerializer(
        required=False,
        help_text="Site agent configuration, for site agent offerings",
    )


class CategoryByTitleField(serializers.SlugRelatedField):
    """Resolve a category by title, returning 400 (not 500) on an ambiguous title.

    Category titles are not unique, so a plain ``SlugRelatedField`` lookup can
    raise ``MultipleObjectsReturned``, which would surface as a 500.
    """

    def to_internal_value(self, data):
        try:
            return super().to_internal_value(data)
        except MultipleObjectsReturned:
            raise serializers.ValidationError(
                f"Multiple categories match title '{data}'. Resolve the duplicate "
                "category titles, or omit the category to use the value from the "
                "imported data."
            )


class OfferingImportParametersSerializer(serializers.Serializer):
    """
    Serializer to configure offering import parameters.

    Controls how the offering data should be imported and mapped.
    """

    customer = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Customer.objects.all(),
        required=False,
        allow_null=True,
        help_text="Target customer for imported offering. If not provided, uses current user's customer",
    )
    category = CategoryByTitleField(
        slug_field="title",
        queryset=models.Category.objects.all(),
        required=False,
        allow_null=True,
        help_text="Target category name for imported offering. If not provided, uses category from export data",
    )
    project = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Project.objects.all(),
        required=False,
        allow_null=True,
        help_text="Target project for imported offering (optional)",
    )
    import_components = serializers.BooleanField(
        default=True, help_text="Import offering components"
    )
    import_plans = serializers.BooleanField(
        default=True, help_text="Import offering plans"
    )
    import_screenshots = serializers.BooleanField(
        default=True, help_text="Import offering screenshots"
    )
    import_files = serializers.BooleanField(
        default=True, help_text="Import offering files"
    )
    import_endpoints = serializers.BooleanField(
        default=True, help_text="Import offering access endpoints"
    )
    import_organization_groups = serializers.BooleanField(
        default=False,
        help_text="Import organization groups associations (may fail if groups don't exist)",
    )
    import_terms_of_service = serializers.BooleanField(
        default=True, help_text="Import terms of service configurations"
    )
    import_plugin_options = serializers.BooleanField(
        default=True, help_text="Import plugin options"
    )
    import_secret_options = serializers.BooleanField(
        default=False,
        help_text="Import secret options (WARNING: will overwrite existing secrets)",
    )
    overwrite_existing = serializers.BooleanField(
        default=False,
        help_text="Overwrite existing offering if one with the same name exists",
    )

    @extend_schema_field(OfferingExportDataSerializer)
    class OfferingExportDataField(serializers.JSONField):
        pass

    offering_data = OfferingExportDataField(
        help_text="The exported offering data to import"
    )


class OfferingExportResponseSerializer(serializers.Serializer):
    """Serializer for offering export response."""

    offering_uuid = serializers.UUIDField(help_text="UUID of the exported offering")
    offering_name = serializers.CharField(help_text="Name of the exported offering")
    export_data = OfferingExportDataSerializer(
        help_text="Complete export data containing the offering structure"
    )
    exported_components = serializers.ListField(
        child=serializers.CharField(), help_text="List of exported component types"
    )
    export_timestamp = serializers.DateTimeField(
        help_text="Timestamp when the export was completed"
    )


class OfferingImportResponseSerializer(serializers.Serializer):
    """Serializer for offering import response."""

    imported_offering_uuid = serializers.UUIDField(
        help_text="UUID of the imported offering"
    )
    imported_offering_name = serializers.CharField(
        help_text="Name of the imported offering"
    )
    imported_components = serializers.ListField(
        child=serializers.CharField(), help_text="List of imported component types"
    )
    warnings = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="List of warnings encountered during import",
    )
    import_timestamp = serializers.DateTimeField(
        help_text="Timestamp when the import was completed"
    )


class ProviderResourceTopOfferingSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField()
    offering_name = serializers.CharField()
    count = serializers.IntegerField()


class ProviderResourceMonthlySerializer(serializers.Serializer):
    month = serializers.CharField()
    count = serializers.IntegerField()


class ProviderResourceStatsSerializer(serializers.Serializer):
    """Resource statistics for a service provider."""

    total = serializers.IntegerField(help_text="Total number of resources")
    by_state = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Resource counts grouped by state",
    )
    by_offering = ProviderResourceTopOfferingSerializer(
        many=True,
        help_text="Resource counts grouped by offering",
    )
    monthly = ProviderResourceMonthlySerializer(
        many=True,
        help_text="Monthly resource counts",
    )


class ProviderCustomerTopRevenueSerializer(serializers.Serializer):
    customer_uuid = serializers.UUIDField()
    customer_name = serializers.CharField()
    revenue = serializers.DecimalField(max_digits=20, decimal_places=2, allow_null=True)


class ProviderCustomerTopResourceSerializer(serializers.Serializer):
    customer_uuid = serializers.UUIDField()
    customer_name = serializers.CharField()
    resource_count = serializers.IntegerField()


class ProviderCustomerMonthlySerializer(serializers.Serializer):
    month = serializers.CharField()
    customer_count = serializers.IntegerField()


class ProviderCustomerStatsSerializer(serializers.Serializer):
    """Customer statistics for a service provider."""

    total = serializers.IntegerField(help_text="Total number of customers")
    new_this_month = serializers.IntegerField(help_text="New customers this month")
    top_by_revenue = ProviderCustomerTopRevenueSerializer(
        many=True,
        help_text="Top customers by revenue",
    )
    top_by_resources = ProviderCustomerTopResourceSerializer(
        many=True,
        help_text="Top customers by resource count",
    )
    monthly = ProviderCustomerMonthlySerializer(
        many=True,
        help_text="Monthly customer counts",
    )


class ProviderOfferingPlanStatsSerializer(serializers.Serializer):
    plan_uuid = serializers.UUIDField()
    plan_name = serializers.CharField()
    usage = serializers.IntegerField()
    limit = serializers.IntegerField(allow_null=True)
    utilization = serializers.FloatField(allow_null=True)


class ProviderOfferingStatsItemSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField()
    offering_name = serializers.CharField()
    category_name = serializers.CharField()
    state = serializers.CharField()
    active_resources = serializers.IntegerField()
    total_resources = serializers.IntegerField()
    revenue = serializers.DecimalField(max_digits=20, decimal_places=2, allow_null=True)
    plans = ProviderOfferingPlanStatsSerializer(many=True)


class ProviderOfferingStatsSerializer(serializers.Serializer):
    """Offering performance statistics for a service provider."""

    offerings = ProviderOfferingStatsItemSerializer(
        many=True,
        help_text="Offering statistics including resources, revenue, and utilization",
    )


class OfferingCostsSummarySerializer(serializers.Serializer):
    """Summary statistics for offering costs."""

    total_cost = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        help_text="Total cost of all active resources across all offerings",
    )
    offering_count = serializers.IntegerField(
        help_text="Number of offerings with active resources"
    )
    average_cost = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        help_text="Average cost per offering",
    )


class CustomerMemberSummarySerializer(serializers.Serializer):
    """Summary statistics for customer members."""

    total_organizations = serializers.IntegerField(
        help_text="Total number of organizations"
    )
    total_members = serializers.IntegerField(
        help_text="Total number of members across all organizations"
    )
    organizations_with_resources = serializers.IntegerField(
        help_text="Number of organizations with active resources"
    )
    average_members_per_org = serializers.IntegerField(
        help_text="Average number of members per organization"
    )


class ProjectClassificationSummarySerializer(serializers.Serializer):
    """Summary statistics for project classification."""

    total_projects = serializers.IntegerField(help_text="Total number of projects")
    academic_projects = serializers.IntegerField(
        help_text="Number of academic projects (industry_flag=False)"
    )
    industry_projects = serializers.IntegerField(
        help_text="Number of industry projects (industry_flag=True)"
    )


class OpenStackInstanceReportSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(help_text="Instance UUID")
    name = serializers.CharField(help_text="Instance name")
    created = serializers.DateTimeField(help_text="Creation timestamp")
    cores = serializers.IntegerField(help_text="Number of vCPUs")
    ram = serializers.IntegerField(help_text="RAM in MiB")
    disk = serializers.IntegerField(help_text="Root disk in MiB")
    flavor_name = serializers.CharField(help_text="Flavor name")
    flavor_disk = serializers.IntegerField(help_text="Flavor disk in MiB")
    image_name = serializers.CharField(help_text="Image name")
    hypervisor_hostname = serializers.CharField(help_text="Hypervisor hostname")
    runtime_state = serializers.CharField(
        help_text="Runtime state (e.g. ACTIVE, SHUTOFF)"
    )
    state = serializers.CharField(help_text="Provisioning state")
    availability_zone_name = serializers.CharField(
        allow_null=True, help_text="Availability zone name"
    )
    start_time = serializers.DateTimeField(
        allow_null=True, help_text="Last start time of the VM"
    )
    service_settings_uuid = serializers.UUIDField(help_text="Cluster UUID")
    service_settings_name = serializers.CharField(help_text="Cluster name")
    tenant_uuid = serializers.UUIDField(help_text="Tenant UUID")
    tenant_name = serializers.CharField(help_text="Tenant name")
    project_uuid = serializers.UUIDField(help_text="Project UUID")
    project_name = serializers.CharField(help_text="Project name")
    customer_uuid = serializers.UUIDField(help_text="Customer UUID")
    customer_name = serializers.CharField(help_text="Customer name")
    customer_abbreviation = serializers.CharField(help_text="Customer abbreviation")
    volume_count = serializers.IntegerField(help_text="Number of attached volumes")
    total_volume_size_mb = serializers.IntegerField(
        help_text="Total attached volume size in MiB"
    )
    floating_ip_count = serializers.IntegerField(help_text="Number of floating IPs")
    port_count = serializers.IntegerField(help_text="Number of ports")
    internal_ips = serializers.ListField(
        child=serializers.CharField(), help_text="List of internal IP addresses"
    )
    external_ips = serializers.ListField(
        child=serializers.CharField(), help_text="List of external IP addresses"
    )


class OpenStackInstanceAggregateSerializer(serializers.Serializer):
    group_key = serializers.CharField(help_text="Group key value")
    group_label = serializers.CharField(help_text="Human-readable group label")
    instance_count = serializers.IntegerField(help_text="Number of instances")
    total_cores = serializers.IntegerField(help_text="Total vCPUs")
    total_ram_mb = serializers.IntegerField(help_text="Total RAM in MiB")
    total_disk_mb = serializers.IntegerField(help_text="Total disk in MiB")
    total_volume_size_mb = serializers.IntegerField(
        help_text="Total attached volume size in MiB"
    )
    total_floating_ips = serializers.IntegerField(
        help_text="Total number of floating IPs"
    )


class ArticleCodeUpdatePreviewSerializer(serializers.Serializer):
    search = serializers.CharField(
        max_length=30,
        min_length=1,
        help_text="Substring to search for in article codes.",
    )
    replace = serializers.CharField(
        max_length=30,
        allow_blank=True,
        default="",
        help_text="Replacement string.",
    )
    offering_category_uuid = serializers.UUIDField(
        required=False,
        help_text="Filter by offering category UUID.",
    )
    offering_customer_uuid = serializers.UUIDField(
        required=False,
        help_text="Filter by service provider (customer) UUID.",
    )
    offering_state = NaturalChoiceField(
        choices=OfferingStates.CHOICES,
        required=False,
        help_text="Filter by offering state.",
    )
    offering_name = serializers.CharField(
        required=False,
        help_text="Filter by offering name (case-insensitive substring match).",
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        search = attrs["search"]
        replace = attrs.get("replace", "")
        max_length = 30
        # Check that replacement won't produce article codes exceeding max_length.
        # Worst case: the entire article code is the search string repeated.
        if len(replace) > len(search):
            growth = len(replace) - len(search)
            max_occurrences = max_length // len(search)
            if max_length + growth * max_occurrences > max_length:
                # We can't predict exact length without seeing real data,
                # so we validate individual results in the view.
                pass
        return attrs


class ArticleCodeUpdateApplySerializer(ArticleCodeUpdatePreviewSerializer):
    component_uuids = serializers.ListField(
        child=serializers.UUIDField(),
        min_length=1,
        help_text="UUIDs of components to update (from preview results).",
    )


class ArticleCodeUpdatePreviewItemSerializer(serializers.Serializer):
    component_uuid = serializers.UUIDField()
    component_type = serializers.CharField()
    component_name = serializers.CharField()
    offering_uuid = serializers.UUIDField()
    offering_name = serializers.CharField()
    offering_customer_name = serializers.CharField()
    old_article_code = serializers.CharField()
    new_article_code = serializers.CharField()


class ArticleCodeUpdateApplyResponseSerializer(serializers.Serializer):
    updated_count = serializers.IntegerField()


class GlauthTreeScopeSerializer(serializers.Serializer):
    """Scope reference inside a glauth tree group entry."""

    type = serializers.ChoiceField(
        choices=["resource", "resource_project", "project", "user"]
    )
    uuid = serializers.CharField()
    name = serializers.CharField(allow_blank=True, allow_null=True)
    slug = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    resource_uuid = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


GLAUTH_GROUP_KIND_CHOICES = (
    ("project", "project"),
    ("provider_project", "provider_project"),
    ("resource_role", "resource_role"),
    ("resource_project_role", "resource_project_role"),
    ("personal", "personal"),
)


class GlauthTreeGroupSerializer(serializers.Serializer):
    gid = serializers.IntegerField()
    name = serializers.CharField()
    kind = serializers.ChoiceField(choices=GLAUTH_GROUP_KIND_CHOICES)
    scope = GlauthTreeScopeSerializer()
    role = serializers.CharField(allow_null=True)
    members = serializers.ListField(child=serializers.CharField())


class GlauthTreeMembershipSerializer(serializers.Serializer):
    gid = serializers.IntegerField()
    group_name = serializers.CharField()
    kind = serializers.ChoiceField(choices=GLAUTH_GROUP_KIND_CHOICES)
    role = serializers.CharField(allow_null=True)


class GlauthTreeUserSerializer(serializers.Serializer):
    username = serializers.CharField()
    uidnumber = serializers.IntegerField(allow_null=True)
    disabled = serializers.BooleanField()
    personal_group = serializers.IntegerField(allow_null=True)
    mail = serializers.CharField(allow_blank=True, allow_null=True)
    givenname = serializers.CharField(allow_blank=True, allow_null=True)
    sn = serializers.CharField(allow_blank=True, allow_null=True)
    login_shell = serializers.CharField(allow_blank=True, allow_null=True)
    home_dir = serializers.CharField(allow_blank=True, allow_null=True)
    ssh_keys = serializers.ListField(child=serializers.CharField())
    memberships = GlauthTreeMembershipSerializer(many=True)


class GlauthTreeRobotAccountSerializer(serializers.Serializer):
    username = serializers.CharField()
    uidnumber = serializers.IntegerField(allow_null=True)
    personal_group = serializers.IntegerField(allow_null=True)
    login_shell = serializers.CharField(allow_blank=True, allow_null=True)
    home_dir = serializers.CharField(allow_blank=True, allow_null=True)
    ssh_keys = serializers.ListField(child=serializers.CharField())


class GlauthTreeOfferingSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()
    slug = serializers.CharField(allow_null=True, allow_blank=True)


class GlauthTreeSerializer(serializers.Serializer):
    """Structured glauth view returned by `glauth_tree` actions.

    Shared shape consumed by the JSON endpoint and (internally) by the
    TOML emitter so the two stay in sync.
    """

    offering = GlauthTreeOfferingSerializer()
    groups = GlauthTreeGroupSerializer(many=True)
    users = GlauthTreeUserSerializer(many=True)
    robot_accounts = GlauthTreeRobotAccountSerializer(many=True)


class ProviderGlauthTreeSerializer(serializers.Serializer):
    """One GLAuth directory across the offerings of a provider that share accounts."""

    offerings = GlauthTreeOfferingSerializer(many=True)
    groups = GlauthTreeGroupSerializer(many=True)
    users = GlauthTreeUserSerializer(many=True)
    robot_accounts = GlauthTreeRobotAccountSerializer(many=True)
    warnings = serializers.ListField(
        child=serializers.CharField(),
        help_text="Disagreements between the offerings that could not be merged.",
    )


set_override(
    ProviderOfferingDetailsSerializer,
    "optional_fields",
    ["secret_options", "service_attributes"],
)


core_signals.pre_serializer_fields.connect(
    sender=structure_serializers.CustomerSerializer,
    receiver=add_service_provider,
)
core_signals.pre_serializer_fields.connect(
    sender=structure_serializers.CustomerSerializer,
    receiver=add_service_provider_url,
)
core_signals.pre_serializer_fields.connect(
    sender=structure_serializers.CustomerSerializer,
    receiver=add_service_provider_uuid,
)
core_signals.pre_serializer_fields.connect(
    sender=structure_serializers.ProjectSerializer,
    receiver=add_marketplace_resource_count,
)
core_signals.pre_serializer_fields.connect(
    sender=ProviderOfferingDetailsSerializer,
    receiver=add_integration_status,
)
