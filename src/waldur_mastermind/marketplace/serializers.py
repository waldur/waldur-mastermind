import copy
import dataclasses
import datetime
import functools
import ipaddress
import json
import logging
import math
import re
import uuid as uuid_lib
from collections.abc import Callable, Mapping
from decimal import Decimal, localcontext
from typing import Literal, cast

import jwt
import regex
from dateutil.parser import parse as parse_datetime
from dateutil.relativedelta import relativedelta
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
    Exists,
    Manager,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Sum,
)
from django.urls import resolve
from django.utils import timezone
from django.utils.text import slugify
from django.utils.translation import gettext_lazy as _
from django_fsm import TransitionNotAllowed
from drf_spectacular.drainage import set_override
from drf_spectacular.utils import extend_schema_field
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.permissions import SAFE_METHODS
from rest_framework.reverse import reverse
from rest_framework.utils import html

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist import utils as checklist_utils
from waldur_core.configuration import config
from waldur_core.core import access, encryption, yaml_utils
from waldur_core.core import models as core_models
from waldur_core.core import serializers as core_serializers
from waldur_core.core import signals as core_signals
from waldur_core.core import utils as core_utils
from waldur_core.core import validators as core_validators
from waldur_core.core.chart_spec import ChartSpecSerializer
from waldur_core.core.enums import CoreStates, ReviewStates
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.fields import NaturalChoiceField
from waldur_core.core.mixins import GetValueMixin
from waldur_core.core.models import (
    DESCRIPTION_LENGTH,
    NAME_LENGTH,
    User,
    get_ssh_key_fingerprints,
)
from waldur_core.core.permissions import has_staff_access, has_support_access
from waldur_core.core.validators import BackendURLValidator, validate_ssh_public_key
from waldur_core.media.validators import ImageValidator
from waldur_core.permissions import models as permission_models
from waldur_core.permissions import serializers as permission_serializers
from waldur_core.permissions.enums import TYPE_MAP, PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.pat_filtering import PATScopeListFilter
from waldur_core.permissions.utils import (
    build_role_index,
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
from waldur_core.structure.enums import ProjectKind
from waldur_core.structure.executors import ServiceSettingsCreateExecutor
from waldur_core.structure.filters import is_read_only_project_action
from waldur_core.structure.managers import (
    filter_queryset_for_user,
    get_connected_customers,
    get_read_only_only_project_ids,
)
from waldur_core.structure.serializers import get_options_serializer_class
from waldur_mastermind.common import formula as common_formula
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.common.exceptions import TransactionRollback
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
    SECRET_SOURCES,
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
    strip_hidden_options,
    strip_non_input_options,
    strip_option_affixes,
    validate_cidr_policy,
    validate_ipsec_policy,
    validate_options,
    validate_secret_policy,
)
from waldur_mastermind.common.utils import prices_are_equal
from waldur_mastermind.invoices.models import Invoice, InvoiceItem
from waldur_mastermind.invoices.serializers import (
    PaymentProfileSerializer,
    get_payment_profiles,
)
from waldur_mastermind.marketplace import (
    agent_configuration as site_agent_configuration,
)
from waldur_mastermind.marketplace import (
    consistency,
    k8s_sites,
    offering_merge_coverage,
    offering_templates,
)
from waldur_mastermind.marketplace.billing_utils import convert_slurm_usage
from waldur_mastermind.marketplace.enums import (
    DEPLOYMENT_MODE_MANAGED,
    DEPLOYMENT_MODE_SELF_MANAGED,
    INSTANCE_METRIC_KEYS,
    LEGACY_SITE_AGENT_OFFERING,
    MAX_LIMIT_DECIMAL_PLACES,
    OPENSTACK_TENANT_OFFERING,
    SITE_AGENT_OFFERING,
    SWAPPABLE_OFFERING_TYPES,
    VOLUME_METRIC_KEYS,
    AccountScopes,
    AccountSettingSources,
    BillingModes,
    BillingTypes,
    CourseAccountState,
    DiscountAggregations,
    LimitPeriods,
    MaintenanceTimingBucket,
    MissingUsagePolicies,
    OfferingStates,
    OfferingUserRuntimeStates,
    OfferingUserStates,
    OfferingUserStatesType,
    OrderFlowChoices,
    OrderStates,
    OrderStatesType,
    OrderTypes,
    RenewalLimitDecreasePolicies,
    RenewalTerms,
    ResourceAction,
    ResourceApiKeyActions,
    ResourceStates,
    ResourceStatesType,
    RobotAccountStates,
    S3BrowserFlavors,
    S3VersioningStatuses,
    ServiceAccountState,
    ServiceAccountStatesType,
    SpendingLimitPeriods,
    SwitchBillingModes,
    UsageLimitAction,
    normalize_offering_type,
)
from waldur_mastermind.marketplace.fields import PublicPlanField
from waldur_mastermind.marketplace.plugins import manager
from waldur_mastermind.marketplace.processors import CreateResourceProcessor
from waldur_mastermind.marketplace.utils import (
    MAX_EXPIRATION_REMINDER_DAYS,
    MAX_EXPIRATION_REMINDERS,
    UsernameGenerationPolicy,
    check_pending_order_exists,
    get_service_provider_resources,
    get_service_provider_user_ids,
    parse_date,
    validate_attributes,
    validate_end_date,
    validate_limits,
)

from . import (
    api_key_spending_limits,
    attribute_types,
    billing_mode,
    daily_usage,
    derived_limits,
    display_limits,
    hooks,
    k8s_egress,
    log,
    model_lists,
    models,
    network_options,
    order_callback,
    order_flow_description,
    permissions,
    plugins,
    posix_ids,
    project_groups,
    spending_limits,
    utils,
)

# The smallest price step, used to render prices with a fixed number of places.
PRICE_QUANTUM = Decimal(1).scaleb(-common_mixins.PRICE_DECIMAL_PLACES)

logger = logging.getLogger(__name__)

MAX_ORDER_NOTIFICATION_EMAILS = 10
MAX_ORDER_NOTIFICATION_ROLES = 10
# Items in one report of usage per day: every day of two months for sixteen
# components, or of a year for two. Each item is a row written under a lock.
MAX_DAILY_USAGE_ITEMS = 1000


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
API_KEY_MANAGEMENT_OPTIONS = {
    "api_key_limits": True,
    "api_key_daily_usage": False,
}


def validate_api_key_options(instance, plugin_options):
    """Per-key limits and per-key daily usage are part of key management.

    Turning either on needs ``enable_api_key_provisioning``. One already on is
    left as it is, so key management can be switched off on its own and back on
    with the same settings: nothing reads them while it is off.
    """
    if not plugin_options:
        return
    stored = dict((instance.plugin_options or {}) if instance else {})
    if {**stored, **plugin_options}.get("enable_api_key_provisioning"):
        return
    turned_on = [
        name
        for name, default in API_KEY_MANAGEMENT_OPTIONS.items()
        if plugin_options.get(name) is True and stored.get(name, default) is not True
    ]
    if turned_on:
        raise rf_exceptions.ValidationError(
            {
                "plugin_options": _("%s needs enable_api_key_provisioning.")
                % ", ".join(turned_on)
            }
        )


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
        allowed = permissions.can_update_agent_configuration(request, offering)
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
_POSIX_PATH_RE = re.compile(r"/[A-Za-z0-9_./-]+")


def validate_posix_path(value, field):
    if value and (not _POSIX_PATH_RE.fullmatch(value) or ".." in value):
        raise serializers.ValidationError(
            f"{field} must be an absolute path containing only letters, digits, "
            "'_', '-', '.' and '/', with no '..'."
        )
    return value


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
            conflicts = utils.provider_username_conflicts(self.instance)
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
            adopted = utils.adopt_provider_accounts(instance)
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


class PosixIdPoolSerializer(
    core_serializers.AugmentedSerializerMixin,
    core_serializers.RestrictedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    service_provider = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.ServiceProvider.objects.all(),
        required=False,
        allow_null=True,
    )
    offering = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Offering.objects.all(),
        required=False,
        allow_null=True,
    )
    customer_uuid = serializers.ReadOnlyField(source="customer.uuid")
    customer_name = serializers.ReadOnlyField(source="customer.name")
    scope = serializers.ReadOnlyField()
    uid_used = serializers.SerializerMethodField()
    gid_used = serializers.SerializerMethodField()
    group_gid_used = serializers.SerializerMethodField()
    uid_utilization = serializers.SerializerMethodField()
    gid_utilization = serializers.SerializerMethodField()
    group_gid_utilization = serializers.SerializerMethodField()

    class Meta:
        model = models.PosixIdPool
        fields = (
            "url",
            "uuid",
            "created",
            "description",
            "service_provider",
            "offering",
            "min_uid",
            "max_uid",
            "next_uid",
            "min_gid",
            "max_gid",
            "next_gid",
            "min_group_gid",
            "max_group_gid",
            "next_group_gid",
            "customer_uuid",
            "customer_name",
            "scope",
            "uid_used",
            "gid_used",
            "group_gid_used",
            "uid_utilization",
            "gid_utilization",
            "group_gid_utilization",
        )
        protected_fields = ("service_provider", "offering")
        read_only_fields = ("next_uid", "next_gid", "next_group_gid")
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-posix-id-pool-detail",
            },
            "min_group_gid": {
                "help_text": _(
                    "First GID of the range reserved for provider project "
                    "groups. Without it, project groups draw from the GID range."
                )
            },
            "max_group_gid": {
                "help_text": _("Last GID of the range reserved for project groups.")
            },
        }

    def _used(self, pool, namespace) -> int:
        # ``uid_used``/``gid_used`` are annotated by PosixIdPoolViewSet.get_queryset;
        # fall back to 0 on detail views / schema generation where they are absent.
        return getattr(pool, f"{namespace}_used", 0) or 0

    @extend_schema_field(serializers.IntegerField())
    def get_uid_used(self, pool) -> int:
        return self._used(pool, "uid")

    @extend_schema_field(serializers.IntegerField())
    def get_gid_used(self, pool) -> int:
        return self._used(pool, "gid")

    @extend_schema_field(serializers.IntegerField())
    def get_group_gid_used(self, pool) -> int:
        return self._used(pool, "group_gid")

    def _utilization(self, pool, namespace):
        min_v = getattr(pool, f"min_{namespace}")
        max_v = getattr(pool, f"max_{namespace}")
        if min_v is None:
            return None  # namespace not managed by this pool
        capacity = max_v - min_v + 1
        used = self._used(pool, namespace)
        return round(used / capacity * 100, 2) if capacity else 0.0

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_uid_utilization(self, pool):
        return self._utilization(pool, "uid")

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_gid_utilization(self, pool):
        return self._utilization(pool, "gid")

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_group_gid_utilization(self, pool):
        return self._utilization(pool, "group_gid")

    def validate(self, attrs):
        if not self.instance:
            scopes = [attrs.get("service_provider"), attrs.get("offering")]
            if sum(scope is not None for scope in scopes) != 1:
                raise serializers.ValidationError(
                    _("Exactly one of service_provider or offering must be set.")
                )
            scope = next(scope for scope in scopes if scope is not None)
            customer = scope.customer
            if not models.ServiceProvider.objects.filter(customer=customer).exists():
                raise serializers.ValidationError(
                    _("The scope's customer must be a service provider.")
                )
            if isinstance(scope, models.ServiceProvider):
                scope_exists = models.PosixIdPool.objects.filter(
                    service_provider=scope
                ).exists()
            else:
                scope_exists = models.PosixIdPool.objects.filter(
                    offering=scope
                ).exists()
            if scope_exists:
                raise serializers.ValidationError(
                    _("A POSIX ID pool already exists for this scope.")
                )
            if not has_permission(
                self.context["request"],
                PermissionEnum.MANAGE_POSIX_ID_POOL,
                customer,
            ):
                raise PermissionDenied()

        def field(name, default=None):
            if name in attrs:
                return attrs[name]
            return getattr(self.instance, name) if self.instance else default

        candidate = models.PosixIdPool(
            service_provider=field("service_provider"),
            offering=field("offering"),
            min_uid=field("min_uid"),
            max_uid=field("max_uid"),
            min_gid=field("min_gid"),
            max_gid=field("max_gid"),
            min_group_gid=field("min_group_gid"),
            max_group_gid=field("max_group_gid"),
        )
        # Mirror update()'s high-water-mark handling so validate_pool sees the
        # same next the save will persist. A namespace with no min is unmanaged
        # (next null); a newly-added namespace starts its pointer at min; an
        # existing one rides its pointer down into any shrunk bounds (allowed as
        # long as no *active* value is excluded — the per-namespace guard below).
        for ns in posix_ids.RANGES:
            new_min = getattr(candidate, f"min_{ns}")
            new_max = getattr(candidate, f"max_{ns}")
            # Unmanaged, or a partial (min/max mismatch) namespace validate_pool
            # will reject below — either way leave next null and don't compute
            # on a None bound.
            if new_min is None or new_max is None:
                setattr(candidate, f"next_{ns}", None)
                continue
            current = getattr(self.instance, f"next_{ns}") if self.instance else None
            base = current if current is not None else new_min
            setattr(candidate, f"next_{ns}", min(max(base, new_min), new_max + 1))
        if self.instance:
            candidate.pk = self.instance.pk
        # Reused under a provider lock in create()/update() to close the
        # check-then-save race on the overlap validation.
        self._candidate = candidate
        try:
            posix_ids.validate_pool(candidate)
        except ValidationError as exc:
            raise serializers.ValidationError(exc.messages)

        if self.instance:
            self._check_allocated_values()
        return attrs

    def _check_allocated_values(self):
        """Refuse bounds that would leave allocated values outside every range."""
        new = self._candidate
        # Every active value must stay inside a range recorded in its
        # column: a UID in the UID range, a GID in the GID range or in the
        # group GID range.
        for ns in posix_ids.NAMESPACES:
            ranges = [r for r in posix_ids.RANGES if posix_ids.column(r) == ns]
            active = models.PosixIdentity.objects.filter(
                pool=self.instance,
                released_at__isnull=True,
                **{f"{ns}__isnull": False},
            )
            inside = Q()
            was_inside = Q()
            for r in ranges:
                if getattr(new, f"min_{r}") is not None:
                    inside |= Q(
                        **{
                            f"{ns}__gte": getattr(new, f"min_{r}"),
                            f"{ns}__lte": getattr(new, f"max_{r}"),
                        }
                    )
                if getattr(self.instance, f"min_{r}") is not None:
                    was_inside |= Q(
                        **{
                            f"{ns}__gte": getattr(self.instance, f"min_{r}"),
                            f"{ns}__lte": getattr(self.instance, f"max_{r}"),
                        }
                    )
            # Only values the change pushes out matter: one pinned outside
            # every range on purpose must not block unrelated updates.
            if not was_inside:
                continue
            active = active.filter(was_inside)
            out_of_bounds = active.exclude(inside) if inside else active
            if not out_of_bounds.exists():
                continue
            for r in ranges:
                old_min = getattr(self.instance, f"min_{r}")
                if old_min is None:
                    continue
                pushed_out = out_of_bounds.filter(
                    **{
                        f"{ns}__gte": old_min,
                        f"{ns}__lte": getattr(self.instance, f"max_{r}"),
                    }
                ).order_by(ns)
                if not pushed_out.exists():
                    continue
                values = posix_ids.describe_values(pushed_out, ns)
                if getattr(new, f"min_{r}") is None:
                    message = _(
                        "Cannot remove the %(range)s range: it holds "
                        "allocated values %(values)s."
                    )
                else:
                    message = _(
                        "The new %(range)s range would leave out allocated "
                        "values %(values)s."
                    )
                raise serializers.ValidationError(
                    message % {"range": posix_ids.range_label(r), "values": values}
                )

    def _save_under_provider_lock(self, save):
        # Overlap validation in validate() and the INSERT/UPDATE happen in
        # separate steps, so two concurrent pool creates for one provider can
        # both pass and produce overlapping pools. Serialize them by locking
        # the provider customer, then re-run the overlap check while we hold it.
        with transaction.atomic():
            structure_models.Customer.objects.select_for_update().get(
                pk=self._candidate.customer.pk
            )
            try:
                posix_ids.validate_pool(self._candidate)
            except ValidationError as exc:
                raise serializers.ValidationError(exc.messages)
            if self.instance:
                # The allocator takes the pool lock; holding it here keeps a
                # value from being handed out between the check and the save.
                models.PosixIdPool.objects.select_for_update().get(pk=self.instance.pk)
                self._check_allocated_values()
            return save()

    def create(self, validated_data):
        # High-water marks start at the bottom of each managed namespace; an
        # unmanaged namespace (no min) keeps its pointer null.
        for ns in posix_ids.RANGES:
            validated_data[f"next_{ns}"] = validated_data.get(f"min_{ns}")
        return self._save_under_provider_lock(
            lambda: super(PosixIdPoolSerializer, self).create(validated_data)
        )

    def update(self, instance, validated_data):
        # Keep each high-water pointer inside the (possibly changed) bounds so
        # the model's next-in-[min, max+1] check constraint still holds; a
        # newly-added namespace starts at min, a removed one goes null.
        for ns in posix_ids.RANGES:
            new_min = validated_data.get(f"min_{ns}", getattr(instance, f"min_{ns}"))
            new_max = validated_data.get(f"max_{ns}", getattr(instance, f"max_{ns}"))
            if new_min is None:
                setattr(instance, f"next_{ns}", None)
                continue
            current = getattr(instance, f"next_{ns}")
            base = current if current is not None else new_min
            setattr(instance, f"next_{ns}", min(max(base, new_min), new_max + 1))
        return self._save_under_provider_lock(
            lambda: super(PosixIdPoolSerializer, self).update(instance, validated_data)
        )


class PosixIdPoolNamespaceStatsSerializer(serializers.Serializer):
    """Utilization statistics of a single namespace (UID or GID) of a pool."""

    min = serializers.IntegerField()
    max = serializers.IntegerField()
    next = serializers.IntegerField()
    capacity = serializers.IntegerField()
    used = serializers.IntegerField()
    utilization = serializers.FloatField()


class PosixIdPoolStatsSerializer(serializers.Serializer):
    """Per-namespace utilization statistics of a POSIX ID pool."""

    uid = PosixIdPoolNamespaceStatsSerializer(allow_null=True)
    gid = PosixIdPoolNamespaceStatsSerializer(allow_null=True)
    group_gid = PosixIdPoolNamespaceStatsSerializer(
        allow_null=True,
        help_text=_("The range reserved for provider project groups, if any."),
    )
    utilization_threshold = serializers.IntegerField()


class PosixIdPoolRepointChangeSerializer(serializers.Serializer):
    """One POSIX identifier that a re-point moves (read-only)."""

    offering_user_uuid = serializers.CharField()
    offering_uuid = serializers.CharField()
    offering_name = serializers.CharField()
    user_uuid = serializers.CharField()
    username = serializers.CharField()
    namespace = serializers.CharField()
    old_value = serializers.IntegerField(allow_null=True)
    new_value = serializers.IntegerField()


class PosixIdPoolLeftBehindConsumerSerializer(serializers.Serializer):
    """A non-user consumer that keeps its value from the previous pool."""

    kind = serializers.CharField()
    uid = serializers.IntegerField(allow_null=True)
    gid = serializers.IntegerField(allow_null=True)
    identity_uuid = serializers.CharField()


class PosixIdPoolRepointSerializer(serializers.Serializer):
    """Impact of re-pointing an offering's existing accounts onto its own pool."""

    changes = PosixIdPoolRepointChangeSerializer(many=True)
    released = serializers.IntegerField(
        help_text="Identities freed in the previously resolved pool. Their values "
        "are withheld from recycling until an operator returns them."
    )
    retained = serializers.IntegerField(
        help_text="Users whose previous identity stays active because this pool "
        "does not manage every namespace they hold a value in."
    )
    other_consumers = PosixIdPoolLeftBehindConsumerSerializer(
        many=True,
        help_text="Robot accounts and groups of the offering that keep their "
        "values from the previously resolved pool; re-pointing moves offering "
        "accounts only.",
    )


class PosixIdPoolRepointRequestSerializer(serializers.Serializer):
    confirm = serializers.BooleanField(
        help_text="Must be true. Re-pointing rewrites identifiers that the "
        "provider's directory and filesystem already carry, so it is never "
        "applied implicitly - preview it first with repoint_preview."
    )


class PosixIdentitySerializer(serializers.HyperlinkedModelSerializer):
    """Audit view of one allocated identity.

    ``offering`` names the offering that first triggered the allocation; a user
    identity is shared by every offering of the provider that resolves to the
    same pool, so it must not be read as the identity's owner.
    """

    pool_uuid = serializers.ReadOnlyField(source="pool.uuid")
    offering_uuid = serializers.ReadOnlyField(source="offering.uuid", allow_null=True)
    offering_name = serializers.ReadOnlyField(source="offering.name", allow_null=True)
    user_uuid = serializers.ReadOnlyField(source="user.uuid", allow_null=True)
    user_username = serializers.ReadOnlyField(source="user.username", allow_null=True)
    consumer_type = serializers.SerializerMethodField()
    consumer_name = serializers.SerializerMethodField()

    class Meta:
        model = models.PosixIdentity
        fields = (
            "url",
            "uuid",
            "created",
            "uid",
            "gid",
            "released_at",
            "recyclable",
            "pool_uuid",
            "offering_uuid",
            "offering_name",
            "user_uuid",
            "user_username",
            "consumer_type",
            "consumer_name",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-posix-identity-detail",
            },
        }

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_consumer_type(self, identity):
        if identity.user_id:
            return "user"
        return identity.content_type.model if identity.content_type_id else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_consumer_name(self, identity):
        # Consumer may be deleted (released rows) and some consumer models
        # have no uuid field — fall back to str() rendering only.
        if identity.user_id:
            return str(identity.user)
        consumer = identity.consumer
        return str(consumer) if consumer is not None else None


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
        read_ony_fields = ("unit_price", "archived")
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
            if not utils.offering_owns_pricing(offering):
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


class PlanUsageRequestSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(
        required=False, help_text="UUID of the offering"
    )
    customer_provider_uuid = serializers.UUIDField(
        required=False, help_text="UUID of the customer provider"
    )
    o = serializers.ChoiceField(
        choices=(
            "usage",
            "limit",
            "remaining",
            "-usage",
            "-limit",
            "-remaining",
        ),
        required=False,
        help_text="Order by field",
    )


class PlanUsageResponseSerializer(serializers.Serializer):
    plan_uuid = serializers.UUIDField(
        read_only=True, source="uuid", help_text="UUID of the plan"
    )
    plan_name = serializers.CharField(
        read_only=True, source="name", help_text="Name of the plan"
    )

    limit = serializers.IntegerField(read_only=True, help_text="Usage limit")
    usage = serializers.IntegerField(read_only=True, help_text="Current usage count")
    remaining = serializers.IntegerField(read_only=True, help_text="Remaining usage")

    offering_uuid = serializers.UUIDField(read_only=True, source="offering.uuid")
    offering_name = serializers.CharField(read_only=True, source="offering.name")

    customer_provider_uuid = serializers.UUIDField(
        read_only=True, source="offering.customer.uuid"
    )
    customer_provider_name = serializers.CharField(
        read_only=True, source="offering.customer.name"
    )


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


class ResourceOptionSecretStatusSerializer(serializers.Serializer):
    """Whether an option's secret is set. Never the secret itself."""

    is_set = serializers.BooleanField()
    source = serializers.ChoiceField(
        choices=SECRET_SOURCES,
        allow_null=True,
        help_text=_("Who set it: the customer or the provider. Null when not set."),
    )
    modified = serializers.DateTimeField(
        allow_null=True, help_text=_("When it was last set. Null when not set.")
    )


OPTION_SECRETS_HELP_TEXT = _(
    "Whether each secret option of the offering is set, by option name. Never "
    "the value; the reveal_option_secret action returns it to whom may read it."
)


def serialize_secret_statuses(statuses) -> dict:
    return {
        name: ResourceOptionSecretStatusSerializer(status).data
        for name, status in statuses.items()
    }


class ResourceOptionSecretNameSerializer(serializers.Serializer):
    option_name = serializers.CharField(
        max_length=255, help_text=_("Name of a secret option of the offering.")
    )

    def validate_option_name(self, value):
        resource = self.context["resource"]
        policy = network_options.secret_policy(resource.offering, value)
        if policy is None:
            raise serializers.ValidationError(
                _("The offering has no secret option of this name.")
            )
        self.policy = policy
        return value


class ResourceOptionSecretSetSerializer(ResourceOptionSecretNameSerializer):
    value = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
        help_text=_(
            "The secret, checked against the option's length limits; on a "
            "single line unless the option is multiline. Never returned."
        ),
    )

    def validate(self, attrs):
        try:
            self.policy.clean(attrs["value"])
        except serializers.ValidationError as e:
            raise serializers.ValidationError({"value": e.detail})
        return attrs


class ResourceOptionSecretValueSerializer(serializers.Serializer):
    option_name = serializers.CharField()
    value = serializers.CharField(help_text=_("The secret in plain text."))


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


class LimitValueField(serializers.FloatField):
    """A component limit, which may be fractional.

    Order.limits and Resource.limits are JSONFields written with the stdlib
    encoder, so the value has to stay JSON-native — a Decimal raises at save
    time. Whole numbers are returned as int so that a limit of 5 keeps
    serialising as 5 rather than 5.0 and existing payloads are unchanged.
    """

    @staticmethod
    def _narrow(value):
        # FloatField, unlike DecimalField, accepts nan and inf, and
        # MinValueValidator waves nan through because every comparison against
        # it is False. Persisting one into a jsonb column is a DataError.
        if not math.isfinite(float(value)):
            raise serializers.ValidationError(_("A valid number is required."))
        return utils.narrow_limit_value(value)

    def to_internal_value(self, data):
        return self._narrow(super().to_internal_value(data))

    def to_representation(self, value):
        # FloatField.to_representation would render a stored 2 as 2.0. These
        # fields are read as well as written — orders and proposal resources
        # both return their limits — so narrowing here too is what keeps an
        # integer-only deployment's payloads byte-identical.
        return self._narrow(value)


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


class SpendingLimitsField(serializers.DictField):
    """``{component_type: {period: amount}}``; a null amount clears that period's limit."""

    child = serializers.DictField(
        child=serializers.FloatField(allow_null=True, min_value=0), allow_null=True
    )


class SpendingLimitBoundsSerializer(serializers.Serializer):
    default = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Amount the order form starts from; the customer may change or clear it.",
    )
    maximum = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Highest limit a customer may set for this period.",
    )

    def to_internal_value(self, data):
        # A misspelt bound would otherwise be dropped, and the period saved
        # without the maximum the provider meant to set.
        if isinstance(data, dict):
            unknown = sorted(set(data) - set(self.fields))
            if unknown:
                raise serializers.ValidationError(
                    _("Unknown keys: %s.") % ", ".join(unknown)
                )
        return super().to_internal_value(data)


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


class SoftwareCatalogUUIDSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(help_text="UUID of the software catalog")


class CatalogSummarySerializer(serializers.ModelSerializer):
    """Summary serializer for SoftwareCatalog used in nested context."""

    supports_cpu_target_restrictions = serializers.BooleanField(read_only=True)

    class Meta:
        model = models.SoftwareCatalog
        fields = (
            "uuid",
            "name",
            "version",
            "description",
            "supports_cpu_target_restrictions",
        )


class PartitionSummarySerializer(serializers.ModelSerializer):
    """Summary serializer for OfferingPartition used in nested context."""

    class Meta:
        model = models.OfferingPartition
        fields = (
            "uuid",
            "partition_name",
            "priority_tier",
            "qos",
            "cpu_arch",
            "gpu_arch",
        )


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


QOS_LIMIT_FIELDS = (
    "name",
    "description",
    "max_nodes",
    "min_nodes",
    "default_time",
    "max_time",
    "grace_time",
    "priority",
    "grp_tres",
    "max_tres_per_job",
    "max_tres_per_node",
    "max_tres_per_user",
    "min_tres_per_job",
    "max_tres_mins_per_job",
    "flags",
)


class OfferingQoSSerializer(serializers.ModelSerializer):
    """Serializer for OfferingQoS model."""

    offering_name = serializers.CharField(source="offering.name", read_only=True)
    offering = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.Offering.objects.all()
    )

    class Meta:
        model = models.SlurmOfferingQoS
        fields = (
            "uuid",
            "created",
            "modified",
            "offering",
            "offering_name",
            *QOS_LIMIT_FIELDS,
        )
        read_only_fields = ("uuid", "created", "modified")


class OfferingQoSUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating OfferingQoS model."""

    qos_uuid = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.SlurmOfferingQoS.objects.all(),
        write_only=True,
    )

    class Meta:
        model = models.SlurmOfferingQoS
        fields = ("qos_uuid", *QOS_LIMIT_FIELDS)


class RemoveQoSSerializer(serializers.Serializer):
    qos_uuid = serializers.UUIDField()


class NestedQoSSerializer(serializers.ModelSerializer):
    """Nested read serializer exposing the QoS catalog on the offering payload."""

    class Meta:
        model = models.SlurmOfferingQoS
        fields = ("uuid", *QOS_LIMIT_FIELDS)


class NestedPartitionQoSSerializer(serializers.ModelSerializer):
    """Nested read serializer for a partition's QoS allow-list entries."""

    qos = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    qos_name = serializers.CharField(source="qos.name", read_only=True)

    class Meta:
        model = models.SlurmPartitionQoS
        fields = ("uuid", "qos", "qos_name", "is_default")


class PartitionQoSItemSerializer(serializers.Serializer):
    qos_uuid = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.SlurmOfferingQoS.objects.all()
    )
    is_default = serializers.BooleanField(default=False)


class SetPartitionQoSSerializer(serializers.Serializer):
    """Replace a partition's QoS allow-list (SLURM AllowQos gate)."""

    partition_uuid = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.OfferingPartition.objects.all(),
        write_only=True,
    )
    qos_options = PartitionQoSItemSerializer(many=True)

    def validate_qos_options(self, value):
        if sum(1 for item in value if item["is_default"]) > 1:
            raise serializers.ValidationError(
                _("At most one QoS option can be the default.")
            )
        return value


class NestedPartitionSerializer(serializers.ModelSerializer):
    """Nested serializer for OfferingPartition model."""

    qos_options = NestedPartitionQoSSerializer(many=True, read_only=True)

    class Meta:
        model = models.OfferingPartition
        fields = (
            "uuid",
            "partition_name",
            "cpu_arch",
            "gpu_arch",
            "cpu_bind",
            "def_cpu_per_gpu",
            "max_cpus_per_node",
            "max_cpus_per_socket",
            "def_mem_per_cpu",
            "def_mem_per_gpu",
            "def_mem_per_node",
            "max_mem_per_cpu",
            "max_mem_per_node",
            "default_time",
            "max_time",
            "grace_time",
            "max_nodes",
            "min_nodes",
            "exclusive_topo",
            "exclusive_user",
            "priority_tier",
            "qos",
            "qos_options",
            "req_resv",
        )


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
        qs = utils.get_plans_available_for_user(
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


set_override(
    ProviderOfferingDetailsSerializer,
    "optional_fields",
    ["secret_options", "service_attributes"],
)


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
        )

    plugin_options = MergedPluginOptionsField(read_only=True)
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
        qs = utils.get_plans_available_for_user(
            user=user, offering=offering, allowed_customer_uuid=customer_uuid
        )
        return BasePublicPlanSerializer(qs, many=True, context=self.context).data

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
        plans = utils.get_plans_available_for_user(request.user, offering)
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

        validate_auto_approve_for_roles_is_staff_only(
            self.context["request"], self.instance, attrs.get("plugin_options", {})
        )
        validate_disable_grace_period_is_staff_only(
            self.context["request"], self.instance, attrs.get("plugin_options", {})
        )
        validate_expiration_reminders_is_staff_only(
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
        utils.create_offering_components(offering, custom_components)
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
        validate_auto_approve_for_roles_is_staff_only(
            request, self.instance, attrs.get("plugin_options", {})
        )
        validate_disable_grace_period_is_staff_only(
            request, self.instance, attrs.get("plugin_options", {})
        )
        validate_expiration_reminders_is_staff_only(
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
        conflicts = utils.provider_username_conflicts(provider, offerings=offerings)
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
            adopted = utils.adopt_provider_accounts(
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


class ComponentQuotaSerializer(serializers.ModelSerializer):
    type = serializers.ReadOnlyField(source="component.type")

    class Meta:
        model = models.ComponentQuota
        fields = ("type", "limit", "usage")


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


class BaseOrderSerializer(BaseItemSerializer):
    class Meta(BaseItemSerializer.Meta):
        model = models.Order
        fields = BaseItemSerializer.Meta.fields + (
            "resource_uuid",
            "resource_type",
            "resource_name",
            "resource_end_date",
            "cost",
            "state",
            "output",
            "output_updated_at",
            "marketplace_resource_uuid",
            "error_message",
            "error_traceback",
            "error_updated_at",
            "accepting_terms_of_service",
            "callback_url",
            "completed_at",
            "request_comment",
            "attachment",
            "type",
            "start_date",
            "slug",
        )

        read_only_fields = (
            "cost",
            "state",
            "error_message",
            "error_traceback",
            "output",
            "output_updated_at",
            "error_updated_at",
            "completed_at",
            "slug",
        )
        protected_fields = (
            "offering",
            "plan",
            "callback_url",
            "request_comment",
            "attachment",
            "start_date",
        )
        extra_kwargs = {
            **BaseItemSerializer.Meta.extra_kwargs,
            "callback_url": {
                "write_only": True,
                "help_text": "Sent by a Waldur that orders from this one through "
                "a remote offering: its public order pull endpoint "
                "(.../api/remote-waldur-api/pull_order/<its order uuid>). "
                "No other URL is accepted. Not stored: order callbacks are off.",
            },
        }

    type = NaturalChoiceField(
        choices=OrderTypes.CHOICES,
        required=False,
        default=OrderTypes.CREATE,
    )
    marketplace_resource_uuid = serializers.UUIDField(
        read_only=True, source="resource.uuid"
    )
    resource_name = serializers.CharField(read_only=True, source="resource.name")
    resource_end_date = serializers.DateField(
        read_only=True, source="resource.end_date", allow_null=True
    )
    resource_uuid = serializers.UUIDField(
        read_only=True, source="resource.backend_uuid", allow_null=True
    )
    resource_type = serializers.CharField(
        read_only=True, source="resource.backend_type", allow_null=True
    )
    state = serializers.SerializerMethodField()
    limits = serializers.DictField(child=LimitValueField(), required=False)
    accepting_terms_of_service = serializers.BooleanField(
        required=False, write_only=True
    )

    def get_state(self, obj) -> OrderStatesType:
        return obj.get_state_display()

    def validate_callback_url(self, value):
        if not value:
            return value
        try:
            # Shape and path only: field validation runs before the order's
            # permission checks, so it must not resolve a caller's host.
            order_callback.check_callback_url_shape(value)
        except order_callback.CallbackUrlRefused as exc:
            raise serializers.ValidationError(str(exc))
        return value

    def get_fields(self):
        fields = super().get_fields()

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        request = self.context["view"].request
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        user = request.user
        # conceal detailed error message from non-system users
        if (
            not user.is_authenticated or (not user.is_staff and not user.is_support)
        ) and "error_traceback" in fields:
            del fields["error_traceback"]
        return fields


class OrderUpdateSerializer(BaseOrderSerializer):
    class Meta(BaseOrderSerializer.Meta):
        fields = ("limits", "attributes", "start_date")
        protected_fields = ()

    def validate_attributes(self, attributes):
        validate_attributes(attributes, self.instance.offering.category)
        return attributes

    def validate(self, attrs):
        options = (self.instance.offering.options or {}).get("options")
        if options and "attributes" in attrs:
            if self.instance.type == OrderTypes.CREATE:
                # Check the edited form values as at order creation (types,
                # pattern) and store them transformed. Required options are
                # not enforced, as an edit may send only some values.
                submitted = attrs["attributes"]
                attrs["attributes"] = validate_options(
                    model_lists.selection_options(self.instance.offering, options),
                    submitted,
                    optional=True,
                    stored=self.instance.attributes,
                )
                model_lists.validate_selection(
                    self.instance.offering, attrs["attributes"]
                )
                # A key sent with the edit replaces the one on the resource.
                self._option_secrets = get_submitted_secrets(options, submitted)
            else:
                attrs["attributes"] = strip_non_input_options(
                    options, strip_hidden_options(options, attrs["attributes"])
                )
        if "attributes" in attrs:
            attrs["attributes"] = network_options.strip_secrets(
                self.instance.offering, attrs["attributes"]
            )
        if "attributes" in attrs:
            attrs["attributes"] = utils.keep_renewal_order_attributes(
                self.instance, attrs["attributes"]
            )
        if self.instance.type == OrderTypes.UPDATE and "attributes" in attrs:
            attrs["attributes"] = self._clean_option_change(attrs["attributes"])
        attributes = attrs.get("attributes", self.instance.attributes) or {}
        if (
            options
            and self.instance.type == OrderTypes.UPDATE
            and "old_limits" in attributes
            and attributes.get("new_options")
            and self.instance.resource
            and ("limits" in attrs or "attributes" in attrs)
        ):
            # A pending change of a formula input: its limits derive from the
            # new value on the order, not the one the resource still holds.
            resource = self.instance.resource
            attrs["limits"] = validate_limits(
                attrs.get("limits", self.instance.limits) or {},
                self.instance.offering,
                resource,
                plan=self.instance.plan,
                attributes=utils.derived_limit_inputs(
                    resource, attributes["new_options"]
                ),
                fallback=resource.limits,
            )
        elif (
            options
            and self.instance.type == OrderTypes.CREATE
            and ("limits" in attrs or "attributes" in attrs)
            and derived_limits.derived_components(options)
        ):
            # A pending order's own options are the ones its limits derive
            # from; the resource's are a copy taken when it was created.
            attrs["limits"] = validate_limits(
                attrs.get("limits", self.instance.limits) or {},
                self.instance.offering,
                self.instance.resource,
                is_creation=True,
                plan=self.instance.plan,
                attributes=attrs.get("attributes", self.instance.attributes),
            )
        elif attrs.get("limits"):
            attrs["limits"] = validate_limits(
                attrs["limits"],
                self.instance.offering,
                self.instance.resource,
                plan=self.instance.plan,
            )
        if options and "attributes" in attrs:
            self._validate_unique_options(attrs["attributes"])
        # Checked last: limits can also be derived from new_options above.
        stored = self.instance.attributes or {}
        if "limits" in attrs and attrs["limits"] != self.instance.limits:
            if stored.get("action") == "renew":
                raise serializers.ValidationError(
                    {
                        "limits": _(
                            "A renewal's limits are part of its quote. "
                            "Place a new renewal to change them."
                        )
                    }
                )
            if self.instance.type == OrderTypes.UPDATE and "old_limits" not in stored:
                # Only a limit change sends its limits to the backend: a plan
                # switch or an option change would write them to the resource
                # alone, and changing limits needs rights its editor may not
                # hold. Edits cannot add old_limits (keep_renewal_order_attributes).
                raise serializers.ValidationError(
                    {
                        "limits": _(
                            "This order does not change limits. Change them "
                            "through update_limits."
                        )
                    }
                )
        # After the checks above, which explain why an order's limits cannot
        # change at all.
        self._validate_limit_increase_only(attrs)
        self._validate_as_created(attrs)
        return attrs

    def _validate_limit_increase_only(self, attrs):
        """An edit may not lower a limit the consumer could not lower by ordering.

        Only the limits the edit changes are checked, so an order placed by
        someone exempt from the restriction can still be edited otherwise.
        """
        order = self.instance
        if (
            order.type != OrderTypes.UPDATE
            or order.resource is None
            or "limits" not in attrs
            or attrs["limits"] == order.limits
        ):
            return
        if permissions.may_lower_increase_only_limits(
            self.context["request"], order.resource, plan=order.plan
        ):
            return
        edited = attrs["limits"] or {}
        stored = order.limits or {}
        checked = dict(order.resource.limits or {})
        for component_type in set(edited) | set(stored):
            if component_type not in edited:
                checked.pop(component_type, None)
            elif edited[component_type] != stored.get(component_type):
                checked[component_type] = edited[component_type]
        utils.validate_limit_increase_only(order.resource, checked, plan=order.plan)

    def _clean_option_change(self, attributes):
        """An option change is edited only as update_options would make it
        (``clean_option_change``), and stays a change from the options it
        was placed over."""
        stored = self.instance.attributes or {}
        attributes = dict(attributes or {})
        if "old_options" in stored:
            attributes["old_options"] = stored["old_options"]
        else:
            attributes.pop("old_options", None)
        if "new_options" not in stored:
            # Even null: an order carrying the key executes as an option change,
            # without the backend call a plan switch makes, and changing
            # options needs rights its editor may not hold.
            if attributes.pop("new_options", None) is not None:
                raise serializers.ValidationError(
                    {
                        "attributes": _(
                            "This order does not change options. Change them "
                            "through update_options."
                        )
                    }
                )
            return attributes
        new_options = attributes.get("new_options")
        if new_options is None:
            attributes["new_options"] = stored["new_options"]
            return attributes
        if new_options != stored["new_options"]:
            attributes["new_options"] = clean_option_change(
                self.instance, new_options, lock=False
            )
            self._validate_derived_inputs(attributes["new_options"])
        return attributes

    def _validate_derived_inputs(self, new_options):
        """Keep an option change ordered as update_options orders it.

        A change of a formula input carries the limits derived from it and
        ``old_limits``; a change of other options carries neither. An edit
        that moved an order from one kind to the other would apply new limits
        without the option, or the option without its limits.
        """
        resource = self.instance.resource
        if resource is None:
            return
        changed = utils.changed_derived_inputs(resource, new_options)
        if bool(changed) == ("old_limits" in (self.instance.attributes or {})):
            return
        raise serializers.ValidationError(
            {
                "attributes": _(
                    "This edit changes which options set limits. Cancel the "
                    "order and change the options through update_options."
                )
            }
        )

    def _validate_as_created(self, attrs):
        """Run the offering's check on the order as edited, with this request.

        It ran at creation against the request that placed the order, which
        is where a personal access token's bindings and the requester's rights
        apply. Execution later runs with the user's own API token, so an edit
        left unchecked would take the order past both.
        """
        order = self.instance
        # A restore order runs through the create processor as well.
        if order.type not in (OrderTypes.CREATE, OrderTypes.RESTORE):
            return
        if "attributes" not in attrs and "limits" not in attrs:
            return
        edited = copy.copy(order)
        edited.attributes = attrs.get("attributes", order.attributes)
        edited.limits = attrs.get("limits", order.limits)
        utils.validate_order(edited, self.context["request"])

    def _validate_unique_options(self, attributes):
        # An edited create order also sets its resource's options (see
        # copy_order_options_to_resource), so both kinds are checked.
        order = self.instance
        if order.type != OrderTypes.CREATE:
            return
        utils.validate_unique_order_values(
            order.offering,
            attributes,
            exclude_resource=order.resource,
            exclude_order=order,
        )

    def update(self, instance, validated_data):
        with transaction.atomic():
            # As approval does: an edit checked against a pending order must
            # not write it back once approval has moved it on.
            locked = models.Order.objects.select_for_update(of=("self",)).get(
                pk=instance.pk
            )
            if locked.state != instance.state or locked.modified != instance.modified:
                # Saved in full below, a stale order would put back what a
                # concurrent edit changed, unchecked.
                raise serializers.ValidationError(
                    _("The order has changed. Reload it and try again.")
                )
            if "attributes" in validated_data:
                # Re-check under the lock, which is held until the order and
                # its resource's options are written.
                utils.lock_offering_for_unique_options(
                    instance.offering,
                    (instance.offering.options or {}).get("options"),
                    (instance.offering.resource_options or {}).get("options"),
                )
                self._validate_unique_options(validated_data["attributes"])
                new_options = validated_data["attributes"].get("new_options")
                if (
                    instance.type == OrderTypes.UPDATE
                    and new_options is not None
                    and new_options != (instance.attributes or {}).get("new_options")
                ):
                    clean_option_change(instance, new_options)
            limits_changed = (
                "limits" in validated_data
                and validated_data["limits"] != instance.limits
            )
            order = super().update(instance, validated_data)
            if limits_changed:
                # Derived limits may have moved with an edited input.
                order.init_cost()
                order.save(update_fields=["cost"])
            if order.type == OrderTypes.CREATE and "attributes" in validated_data:
                utils.copy_order_options_to_resource(order)
                utils.copy_order_attributes_to_resource(order)
                network_options.store_submitted_secrets(
                    order.resource,
                    getattr(self, "_option_secrets", None),
                    self.context["request"].user,
                )
            return order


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
        utils.lock_offering_for_unique_options(order.offering, options)
    utils.validate_unique_options(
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


class OrderApproveByProviderSerializer(serializers.Serializer):
    attributes = serializers.JSONField(required=False)

    def validate_attributes(self, attributes):
        if not attributes:
            return attributes
        order = self.context["view"].get_object()
        new_options = attributes.get("new_options")
        if new_options:
            # The approve view's transaction holds the lock until saved.
            attributes["new_options"] = clean_option_change(order, new_options)
        if order.type == OrderTypes.CREATE:
            options = (order.offering.options or {}).get("options")
            if options:
                # The provider's values are checked and transformed as the
                # ordered ones were, so the checks below see what is stored.
                hidden = get_hidden_options(
                    options, {**(order.attributes or {}), **attributes}
                )
                attributes = validate_options(
                    model_lists.selection_options(order.offering, options),
                    attributes,
                    optional=True,
                    hidden=hidden,
                    stored=order.attributes,
                )
                model_lists.validate_selection(order.offering, attributes)
            self._validate_unique_create_values(order, attributes)
        return network_options.strip_secrets(order.offering, attributes)

    def _validate_unique_create_values(self, order, attributes):
        # The provider's values replace the ordered ones and are copied to the
        # resource's options, so the ones that change are checked. The approve
        # view runs in a transaction, which holds the lock until they are saved.
        current = order.attributes or {}
        changed = {
            key for key, value in attributes.items() if current.get(key) != value
        }
        if not changed:
            return
        utils.lock_offering_for_unique_options(
            order.offering,
            (order.offering.options or {}).get("options"),
            (order.offering.resource_options or {}).get("options"),
        )
        utils.validate_unique_order_values(
            order.offering,
            {**current, **attributes},
            keys=changed,
            exclude_resource=order.resource,
            exclude_order=order,
        )


class OrderProviderInfoSerializer(serializers.Serializer):
    provider_message = core_serializers.HTMLCleanField(required=False, allow_blank=True)
    provider_message_url = serializers.URLField(required=False, allow_blank=True)
    provider_message_attachment = serializers.FileField(required=False)


class OrderConsumerInfoSerializer(serializers.Serializer):
    consumer_message = core_serializers.HTMLCleanField(required=False, allow_blank=True)
    consumer_message_attachment = serializers.FileField(required=False)


class OrderInfoResponseSerializer(serializers.Serializer):
    detail = serializers.CharField(read_only=True)


class DashboardMyOrderSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(read_only=True)
    offering_uuid = serializers.UUIDField(read_only=True)
    offering_name = serializers.CharField(read_only=True)
    resource_uuid = serializers.UUIDField(read_only=True)
    resource_name = serializers.CharField(read_only=True)
    project_uuid = serializers.UUIDField(read_only=True)
    project_name = serializers.CharField(read_only=True)
    customer_uuid = serializers.UUIDField(read_only=True)
    customer_name = serializers.CharField(read_only=True)
    # Both fields are machine-readable values the frontend maps to translated
    # labels, rather than the mixed conventions the underlying enums carry
    # (OrderStates labels are lowercase-hyphen, OrderTypes labels are title
    # case). `type` is therefore lowercased here and gets its own schema enum
    # instead of reusing RequestTypes; `state` already matches OrderState.
    state = serializers.ChoiceField(
        choices=[(value, value) for value in OrderStates.VALUES], read_only=True
    )
    type = serializers.ChoiceField(
        choices=[(value.lower(), value.lower()) for value in OrderTypes.VALUES],
        read_only=True,
    )
    created = serializers.DateTimeField(read_only=True)


class OrderDetailsListSerializer(serializers.ListSerializer):
    """Loads what a page of orders needs once, rather than once per order."""

    def to_representation(self, data):
        orders = list(data.all() if isinstance(data, Manager) else data)
        OrderDetailsSerializer.load_page(orders)
        return super().to_representation(orders)


class OrderDetailsSerializer(BaseOrderSerializer):
    # Apps that add a field to this serializer (see marketplace_support's
    # issue) register here a function that loads what the field reads for a
    # whole page of orders at once.
    page_loaders: list[Callable[[list[models.Order]], None]] = []

    @classmethod
    def load_page(cls, orders: list[models.Order]) -> None:
        statuses = network_options.load_secret_statuses(
            {
                (order.resource_id, order.offering)
                for order in orders
                if order.resource_id
            }
        )
        for order in orders:
            order.option_secret_statuses = statuses.get(order.resource_id, {})
        for loader in cls.page_loaders:
            loader(orders)

    @staticmethod
    def eager_load(queryset):
        """The relations the fields of this serializer read."""
        return queryset.select_related(
            "resource",
            "project",
            "project__customer",
            "offering",
            "offering__customer",
            "offering__category",
            "plan",
            "plan__offering",
            "old_plan",
            "old_plan__offering",
            "created_by",
            "consumer_reviewed_by",
            "provider_reviewed_by",
            "auto_approved_by_rule",
        ).prefetch_related(
            # old_plan_billing_mode / new_plan_billing_mode resolve each plan
            # against its offering's components.
            "plan__offering__components",
            "old_plan__offering__components",
            # fixed_price and activation_price sum the plan's components.
            "plan__components__component",
        )

    class Meta(BaseOrderSerializer.Meta):
        list_serializer_class = OrderDetailsListSerializer
        fields = BaseOrderSerializer.Meta.fields + (
            "url",
            "consumer_reviewed_by",
            "consumer_reviewed_by_full_name",
            "consumer_reviewed_by_username",
            "consumer_reviewed_at",
            "provider_reviewed_by",
            "provider_reviewed_by_full_name",
            "provider_reviewed_by_username",
            "provider_reviewed_at",
            "created_by_username",
            "created_by_full_name",
            "created_by_civil_number",
            "created_by_email",
            "created_by_organization",
            "created_by_organization_country",
            "created_by_organization_registry_code",
            "created_by_organization_vat_code",
            "created_by_organization_address",
            "customer_name",
            "customer_uuid",
            "customer_slug",
            "project_name",
            "project_uuid",
            "project_description",
            "project_slug",
            "old_plan_name",
            "new_plan_name",
            "old_plan_uuid",
            "new_plan_uuid",
            "old_plan_billing_mode",
            "new_plan_billing_mode",
            "old_cost_estimate",
            "new_cost_estimate",
            "can_terminate",
            "fixed_price",
            "activation_price",
            "termination_comment",
            "backend_id",
            "order_subtype",
            "provider_message",
            "provider_message_url",
            "provider_message_attachment",
            "provider_message_updated_at",
            "consumer_message",
            "consumer_message_attachment",
            "consumer_message_updated_at",
            "consumer_rejection_comment",
            "provider_rejection_comment",
            "auto_approved",
            "auto_approved_by_rule_uuid",
            "auto_approved_cost_limit_snapshot",
            "option_secrets",
        )
        extra_kwargs = {
            **BaseOrderSerializer.Meta.extra_kwargs,
            "url": {"lookup_field": "uuid", "view_name": "marketplace-order-detail"},
        }

    auto_approved = serializers.SerializerMethodField()
    option_secrets = serializers.SerializerMethodField(
        help_text=_(
            "Of the order's resource: whether each secret option of the "
            "offering is set, by option name. Never the value."
        )
    )

    @extend_schema_field(
        serializers.DictField(child=ResourceOptionSecretStatusSerializer())
    )
    def get_option_secrets(self, order: models.Order):
        statuses = getattr(order, "option_secret_statuses", None)
        if statuses is None:
            if not order.resource_id:
                return {}
            statuses = network_options.load_secret_statuses(
                [(order.resource_id, order.offering)]
            )[order.resource_id]
        return serialize_secret_statuses(statuses)

    auto_approved_by_rule_uuid = serializers.ReadOnlyField(
        source="auto_approved_by_rule.uuid", allow_null=True
    )
    auto_approved_cost_limit_snapshot = serializers.ReadOnlyField(allow_null=True)

    @extend_schema_field(serializers.BooleanField())
    def get_auto_approved(self, obj) -> bool:
        return obj.auto_approved_by_rule_id is not None

    consumer_reviewed_by = serializers.ReadOnlyField(
        source="consumer_reviewed_by.username",
        allow_null=True,
    )
    consumer_reviewed_by_full_name = serializers.ReadOnlyField(
        source="consumer_reviewed_by.full_name",
        allow_null=True,
    )
    consumer_reviewed_by_username = serializers.ReadOnlyField(
        source="consumer_reviewed_by.username",
        allow_null=True,
    )
    consumer_reviewed_at = serializers.ReadOnlyField(
        allow_null=True,
    )
    provider_reviewed_by = serializers.ReadOnlyField(
        source="provider_reviewed_by.username",
        allow_null=True,
    )
    provider_reviewed_by_full_name = serializers.ReadOnlyField(
        source="provider_reviewed_by.full_name",
        allow_null=True,
    )
    provider_reviewed_by_username = serializers.ReadOnlyField(
        source="provider_reviewed_by.username",
        allow_null=True,
    )
    provider_reviewed_at = serializers.ReadOnlyField(
        allow_null=True,
    )

    created_by_username = serializers.ReadOnlyField(source="created_by.username")
    created_by_full_name = serializers.ReadOnlyField(source="created_by.full_name")
    created_by_civil_number = serializers.ReadOnlyField(
        source="created_by.civil_number",
        allow_null=True,
    )
    created_by_email = serializers.ReadOnlyField(
        source="created_by.email",
        allow_null=True,
    )
    created_by_organization = serializers.ReadOnlyField(
        source="created_by.organization",
        allow_null=True,
    )
    created_by_organization_country = serializers.ReadOnlyField(
        source="created_by.organization_country",
        allow_null=True,
    )
    created_by_organization_registry_code = serializers.ReadOnlyField(
        source="created_by.organization_registry_code",
        allow_null=True,
    )
    created_by_organization_vat_code = serializers.ReadOnlyField(
        source="created_by.organization_vat_code",
        allow_null=True,
    )
    created_by_organization_address = serializers.ReadOnlyField(
        source="created_by.organization_address",
        allow_null=True,
    )

    customer_name = serializers.ReadOnlyField(source="project.customer.name")
    customer_uuid = serializers.UUIDField(
        read_only=True, source="project.customer.uuid"
    )
    customer_slug = serializers.ReadOnlyField(source="project.customer.slug")

    project_name = serializers.ReadOnlyField(source="project.name")
    project_uuid = serializers.UUIDField(read_only=True, source="project.uuid")
    project_description = serializers.ReadOnlyField(source="project.description")
    project_slug = serializers.ReadOnlyField(source="project.slug")

    old_plan_name = serializers.ReadOnlyField(
        source="old_plan.name",
        allow_null=True,
    )
    new_plan_name = serializers.ReadOnlyField(
        source="plan.name",
        allow_null=True,
    )

    old_plan_uuid = serializers.UUIDField(
        read_only=True,
        source="old_plan.uuid",
        allow_null=True,
    )
    new_plan_uuid = serializers.UUIDField(
        read_only=True,
        source="plan.uuid",
        allow_null=True,
    )
    old_plan_billing_mode = serializers.SerializerMethodField()
    new_plan_billing_mode = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_old_plan_billing_mode(self, order):
        """How the previous plan bills (limit, usage, mixed, fixed)."""
        return billing_mode.describe_plan_billing(order.old_plan)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_new_plan_billing_mode(self, order):
        """How the requested plan bills (limit, usage, mixed, fixed)."""
        return billing_mode.describe_plan_billing(order.plan)

    new_cost_estimate = serializers.ReadOnlyField(
        source="cost",
        allow_null=True,
    )
    # The model property is an exact Decimal, but the schema has always declared a
    # number. Left to ModelSerializer, the Decimal rendered as a string whenever the
    # creation-time snapshot existed and as a number when it did not, so the type
    # depended on the order's history and broke clients generated from the schema.
    old_cost_estimate = serializers.FloatField(
        read_only=True,
        help_text="Cost estimate for the old limits, snapshotted when the order was created.",
    )
    # Same mix as above: the plan's Decimal sums for a priced plan, the int 0 otherwise.
    fixed_price = serializers.FloatField(read_only=True)
    activation_price = serializers.FloatField(read_only=True)

    order_subtype = serializers.SerializerMethodField()

    def get_order_subtype(self, order) -> str | None:
        if order.type != OrderTypes.UPDATE:
            return None
        if order.attributes.get("action") == "renew":
            return "renew"
        if "old_limits" in order.attributes:
            return "update_limits"
        if "new_options" in order.attributes:
            return "update_options"
        return "plan_switch"

    can_terminate = serializers.SerializerMethodField()
    termination_comment = serializers.ReadOnlyField()
    consumer_rejection_comment = serializers.ReadOnlyField()
    provider_rejection_comment = serializers.ReadOnlyField()

    def get_can_terminate(self, order: models.Order) -> bool:
        if not plugins.manager.can_cancel_order(order.offering.type):
            return False

        if order.state not in (
            OrderStates.PENDING_CONSUMER,
            OrderStates.PENDING_PROVIDER,
            OrderStates.EXECUTING,
        ):
            return False

        return True


set_override(OrderDetailsSerializer, "optional_fields", ["error_traceback"])


class OrderErrorDetailsSerializer(
    serializers.ModelSerializer, core_serializers.AugmentedSerializerMixin
):
    class Meta:
        model = models.Order
        fields = ("error_message", "error_traceback", "consumer_rejection_comment")
        protected_fields = (
            "error_message",
            "error_traceback",
            "consumer_rejection_comment",
        )


class OrderProviderRejectionSerializer(
    serializers.ModelSerializer, core_serializers.AugmentedSerializerMixin
):
    class Meta:
        model = models.Order
        fields = ("provider_rejection_comment",)
        protected_fields = ("provider_rejection_comment",)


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
    if utils.order_is_previewed(order):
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


def validate_order(order: models.Order, request):
    """Validate order creation."""
    structure_utils.check_customer_blocked_or_archived(order.project.customer)

    if order.offering.state == OfferingStates.UNAVAILABLE:
        raise serializers.ValidationError(_("Offering is not available."))

    if order.type != OrderTypes.TERMINATE:
        structure_utils.check_project_end_date(order.project)

        if order.offering.state not in (
            OfferingStates.ACTIVE,
            OfferingStates.PAUSED,
        ):
            raise serializers.ValidationError(_("Offering is not available."))

    if order.offering.shared:
        validate_public_offering(order, request)
    elif order.type != OrderTypes.TERMINATE:
        # Resources must stay terminable even if the project has left the
        # provider organization since the resource was created.
        validate_private_offering(order, request)

    if check_pending_order_exists(order.resource):
        raise serializers.ValidationError(
            _("Pending order for resource already exists.")
        )
    if config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
        confirm_order_request_user_has_offering_consent(order, request)

    utils.validate_order(order, request)


class OrderCreateSerializer(
    BaseOrderSerializer,
    core_serializers.SlugSerializerMixin,
    structure_serializers.PermissionFieldFilteringMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    customer_uuid = serializers.UUIDField(
        read_only=True, source="project.customer.uuid"
    )
    project_name = serializers.ReadOnlyField(source="project.name")
    project_description = serializers.ReadOnlyField(source="project.description")
    customer_name = serializers.ReadOnlyField(source="project.customer.name")
    # This endpoint always provisions a new resource, so the order it produces
    # is always a CREATE. Accepting a caller-supplied type here would attach an
    # Update/Terminate/Restore order to a freshly built resource, a combination
    # nothing downstream expects.
    type = NaturalChoiceField(choices=OrderTypes.CHOICES, read_only=True)

    # The slug given on create names the new resource, not the order.
    slug_create_permission = PermissionEnum.SET_RESOURCE_SLUG
    slug_model = models.Resource
    slug = serializers.SlugField(
        required=False,
        allow_blank=True,
        max_length=50,
        help_text="Slug of the new resource. Used when the caller is staff or "
        "holds RESOURCE.SET_SLUG on the project, the offering or their "
        "organizations; otherwise ignored.",
    )
    spending_limits = SpendingLimitsField(
        required=False,
        write_only=True,
        help_text="Spending limits of the new resource on its usage-based "
        "components, per period: {component_type: {period: amount}}. Only the "
        "periods each component offers are accepted, up to their maximum.",
    )

    class Meta:
        model = models.Order
        fields = BaseOrderSerializer.Meta.fields + (
            "url",
            "uuid",
            "created",
            "created_by",
            "created_by_username",
            "created_by_full_name",
            "consumer_reviewed_by",
            "consumer_reviewed_at",
            "consumer_reviewed_by_username",
            "consumer_reviewed_by_full_name",
            "project",
            "project_uuid",
            "project_name",
            "project_description",
            "customer_name",
            "customer_uuid",
            "state",
            "cost",
            "type",
            "spending_limits",
        )
        read_only_fields = BaseOrderSerializer.Meta.read_only_fields + (
            "created_by",
            "consumer_reviewed_by",
            "consumer_reviewed_at",
            "attachment",
        )
        related_paths = {
            **BaseOrderSerializer.Meta.related_paths,
            "created_by": ("username", "full_name"),
            "consumer_reviewed_by": ("username", "full_name"),
            "project": ("uuid",),
        }
        extra_kwargs = {
            **BaseOrderSerializer.Meta.extra_kwargs,
            "url": {"lookup_field": "uuid"},
            "created_by": {"lookup_field": "uuid", "view_name": "user-detail"},
            "consumer_reviewed_by": {
                "lookup_field": "uuid",
                "view_name": "user-detail",
                "allow_null": True,
            },
            "consumer_reviewed_by_username": {
                "allow_null": True,
            },
            "consumer_reviewed_by_full_name": {
                "allow_null": True,
            },
            "project": {"lookup_field": "uuid", "view_name": "project-detail"},
        }

    error_message = serializers.ReadOnlyField()

    def get_fields(self):
        fields = super().get_fields()

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        if not config.ENABLE_ORDER_START_DATE:
            fields.pop("start_date", None)
        return fields

    def generate_slug(self, validated_data):
        return models.Order(
            project=validated_data["project"], offering=validated_data["offering"]
        ).generate_slug()

    def get_slug_permission_scope(self, attrs):
        return (
            models.Resource(project=attrs["project"], offering=attrs["offering"]),
            permissions.RESOURCE_SLUG_PERMISSION_SOURCES,
        )

    def validate_project(
        self, project: structure_models.Project
    ) -> structure_models.Project:
        """Validate that the project is not soft-deleted."""
        if project.is_removed:
            raise serializers.ValidationError(
                _("Cannot create orders for terminated projects.")
            )
        return project

    @transaction.atomic
    def create(self, validated_data):
        offering: models.Offering = validated_data["offering"]
        # Re-check under the lock, which @transaction.atomic holds until the
        # resource is written: another order may have taken a unique value
        # since validate() ran.
        utils.lock_offering_for_unique_options(
            offering,
            (offering.options or {}).get("options"),
            (offering.resource_options or {}).get("options"),
        )
        self._validate_unique_options(offering, validated_data.get("attributes") or {})
        return self._create(validated_data)

    def _validate_unique_options(self, offering, attributes):
        utils.validate_unique_order_values(offering, attributes)

    def _create(self, validated_data):
        request = self.context["request"]
        resource = self.build_resource(validated_data)
        resource.save()

        order = self.build_order(validated_data, resource)
        validate_order(order, request)
        self.quotas_validate(order)
        order.init_cost()
        order.save()
        network_options.store_submitted_secrets(
            resource, getattr(self, "_option_secrets", None), request.user
        )
        return order

    def build_resource(self, validated_data) -> models.Resource:
        """The resource the order creates, priced and unsaved.

        Pricing it asks the cost policies whether a new resource may be
        created, so a blocking policy raises here.
        """
        request = self.context["request"]
        project: structure_models.Project = validated_data["project"]
        attributes = validated_data.get("attributes", {})
        resource = models.Resource(
            project=project,
            offering=validated_data["offering"],
            plan=validated_data.get("plan"),
            limits=validated_data.get("limits") or {},
            spending_limits=validated_data.get("spending_limits") or {},
            attributes=attributes,
            name=attributes.get("name") or "",
            slug=validated_data.get("slug") or "",
        )
        # Set end_date BEFORE init_cost so prepaid duration is included.
        # Use order start_date as offset base when it is in the future so
        # max/default termination offsets measure resource lifetime from
        # provisioning, not from order submission (aligned with Homeport).
        end_date = validate_end_date(
            resource.offering,
            resource.created.date(),
            parse_date(attributes.get("end_date")),
            start_date=validated_data.get("start_date"),
            project_end_date=project.end_date,
        )
        if end_date:
            resource.end_date = end_date
            resource.end_date_requested_by = (
                request.user if attributes.get("end_date") else None
            )
        resource.init_cost()

        # Set resource options from offering's resource_options
        resource.options = utils.resource_options_from_attributes(
            validated_data["offering"], attributes
        )
        return resource

    def build_order(self, validated_data, resource: models.Resource) -> models.Order:
        """The create order for ``resource``, unvalidated and unsaved."""
        return models.Order(
            resource=resource,
            project=validated_data["project"],
            created_by=self.context["request"].user,
            offering=validated_data["offering"],
            plan=validated_data.get("plan"),
            attributes=validated_data.get("attributes", {}),
            limits=validated_data.get("limits", {}),
            type=OrderTypes.CREATE,
            start_date=validated_data.get("start_date"),
        )

    def get_filtered_field_names(self):
        return ("project",)

    def quotas_validate(self, order: models.Order):
        try:
            if not order.offering.scope:
                return
        except AttributeError:
            return
        processor_class = manager.get_processor(
            order.offering.type, "create_resource_processor"
        )
        if not issubclass(processor_class, CreateResourceProcessor):
            return
        processor = processor_class(order)
        serializer_class = processor.get_serializer_class()
        if not serializer_class:
            return
        post_data = processor.get_post_data()
        serializer = serializer_class(data=post_data, context=self.context)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                serializer.save()
                raise TransactionRollback()
        except TransactionRollback:
            pass

    def validate(self, attrs):
        """
        Main validation coordinator. Extracts context and calls specific validators.
        """
        attrs = super().validate(attrs)

        # Extract Context
        request = self.context["request"]
        offering: models.Offering = attrs["offering"]
        project: structure_models.Project = attrs["project"]
        attributes = attrs.get("attributes", {})
        accepting_tos = attrs.get("accepting_terms_of_service", False)

        # Execute Validation Blocks
        self._validate_resource_name(attributes)
        self._validate_terms_of_service(request, offering, accepting_tos)
        self._validate_project_not_terminated(project)
        self._validate_project_policy_constraints(project, offering, attributes)
        self._validate_plan_for_create(attrs, offering)
        self._validate_spending_limits(attrs, offering)

        # Prepaid Offering Validation
        prepaid_components = offering.components.filter(is_prepaid=True)
        if prepaid_components.exists():
            self._validate_prepaid_attributes(
                attributes, prepaid_components, attrs.get("start_date")
            )

        self._validate_order_start_date(attrs)
        self._validate_unique_options(offering, attributes)

        return attrs

    def _validate_spending_limits(self, attrs, offering):
        try:
            attrs["spending_limits"] = spending_limits.validate_resource_limits(
                attrs.get("spending_limits"), offering, attrs.get("plan")
            )
        except serializers.ValidationError as error:
            raise serializers.ValidationError({"spending_limits": error.detail})

    def _validate_resource_name(self, attributes):
        name = attributes.get("name") or ""
        if len(name) > NAME_LENGTH:
            raise ValidationError(
                {
                    "attributes.name": _(
                        "Name is too long. Maximum number of symbols is %s"
                    )
                    % NAME_LENGTH
                }
            )

    def _validate_terms_of_service(self, request, offering, accepting_tos):
        """
        Checks if ToS are required and if the user has accepted them.
        """
        if not config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
            return

        if not offering.has_terms_of_service():
            return

        # Staff and support are exempt
        if has_support_access(request):
            return

        # Check if accepted in this request or previously
        if not accepting_tos and not offering.check_user_consent(request.user):
            raise ValidationError(
                _("Terms of service for offering '%s' have not been accepted.")
                % offering
            )

    def _validate_project_not_terminated(self, project):
        """
        Validates that the project is not soft-deleted/terminated.
        Prevents creating new marketplace orders for terminated projects.
        """
        if project.is_removed:
            raise ValidationError(_("Cannot create orders for terminated projects."))

    def _validate_project_policy_constraints(self, project, offering, attributes=None):
        """
        Validates offering-defined constraints on the target project.
        """
        self._validate_minimal_team_count(project, offering)
        self._validate_required_team_role(project, offering)
        self._validate_maximal_resource_count(project, offering)
        if attributes is not None:
            self._validate_unique_resource_per_attribute(project, offering, attributes)

    def _validate_minimal_team_count(self, project, offering):
        min_count_setting = offering.plugin_options.get(
            "minimal_team_count_for_provisioning"
        )
        if not min_count_setting:
            return

        try:
            min_count = int(min_count_setting)
        except (ValueError, TypeError):
            raise ValidationError(
                "Invalid configuration: minimal_team_count_for_provisioning must be an integer."
            )

        project_user_count = project.get_users().count()
        if project_user_count < min_count:
            raise ValidationError(
                _(
                    "Project '%(project)s' does not meet the minimal team size "
                    "required by this offering. Required: %(required)s, Actual: %(actual)s."
                )
                % {
                    "project": project.name,
                    "required": min_count,
                    "actual": project_user_count,
                }
            )

    def _validate_required_team_role(self, project, offering):
        required_role_name = offering.plugin_options.get(
            "required_team_role_for_provisioning"
        )
        if not required_role_name:
            return

        project_ct = ContentType.objects.get_for_model(structure_models.Project)
        role = permission_models.Role.objects.filter(
            name=required_role_name,
            content_type=project_ct,
            is_active=True,
        ).first()

        if not role:
            raise ValidationError(
                _("Configuration Error: The required project role '%s' does not exist.")
                % required_role_name
            )

        if not project.get_users(role).exists():
            raise ValidationError(
                _(
                    "Project '%(project)s' must have at least one user with the role '%(role)s' "
                    "to provision this offering."
                )
                % {"project": project.name, "role": required_role_name}
            )

    def _validate_maximal_resource_count(self, project, offering):
        max_count_setting = offering.plugin_options.get(
            "maximal_resource_count_per_project"
        )
        if max_count_setting is None:
            return

        try:
            limit = int(max_count_setting)
        except (ValueError, TypeError):
            raise ValidationError(
                "Invalid configuration: maximal_resource_count_per_project must be an integer."
            )

        # Count non-terminated resources for this project and offering
        current_count = (
            models.Resource.objects.filter(project=project, offering=offering)
            .exclude(state=models.Resource.States.TERMINATED)
            .count()
        )

        if current_count >= limit:
            raise ValidationError(
                _(
                    "Project '%(project)s' has reached the maximum number of resources (%(limit)s) "
                    "allowed for this offering."
                )
                % {"project": project.name, "limit": limit}
            )

    def _validate_unique_resource_per_attribute(self, project, offering, attributes):
        """
        Validates that only one non-terminated resource per unique attribute value
        exists for a project+offering combination.

        Configuration via offering.plugin_options:
            "unique_resource_per_attribute": "attribute_name"

        Example: With unique_resource_per_attribute="storage_data_type",
        a project can have one "Store" and one "Archive" resource,
        but cannot have two "Store" resources.
        """
        unique_attr = offering.plugin_options.get("unique_resource_per_attribute")
        if not unique_attr:
            return

        new_attr_value = attributes.get(unique_attr)
        if not new_attr_value:
            # Attribute not provided in order - skip validation
            # (attribute validation should catch required fields separately)
            return

        existing = (
            models.Resource.objects.filter(
                project=project,
                offering=offering,
            )
            .exclude(state=models.Resource.States.TERMINATED)
            .filter(attributes__contains={unique_attr: new_attr_value})
            .exists()
        )

        if existing:
            raise ValidationError(
                _(
                    "Project '%(project)s' already has a resource with %(attr)s='%(value)s' "
                    "for this offering. Only one resource per %(attr)s value is allowed."
                )
                % {
                    "project": project.name,
                    "attr": unique_attr,
                    "value": new_attr_value,
                }
            )

    def _validate_prepaid_attributes(
        self,
        attributes,
        prepaid_components: QuerySet[models.OfferingComponent],
        order_start_date=None,
    ):
        """
        Validates attributes specific to prepaid offerings (end_date, duration).
        """

        # Rule 1: 'end_date' is mandatory for prepaid offerings.
        end_date_str = attributes.get("end_date")
        if not end_date_str:
            raise ValidationError(
                {
                    "attributes.end_date": _(
                        "This field is required for prepaid offerings."
                    )
                }
            )

        try:
            end_date = datetime.date.fromisoformat(end_date_str)
        except (ValueError, TypeError):
            raise ValidationError(
                {"attributes.end_date": _("Invalid date format. Use YYYY-MM-DD.")}
            )

        if end_date <= timezone.now().date():
            raise ValidationError(
                {"attributes.end_date": _("End date must be in the future.")}
            )

        # Rule 2: Validate duration against component constraints. The length
        # the client chose is the contract where it is stated: the browser
        # computes end_date from its *local* today, so east of UTC an evening
        # order arrives as N months + 1 day, which the date-derived count would
        # round up to N + 1 and reject against a max of N. Pricing already
        # prefers the stated length (CostEstimateMixin._prepaid_duration_months).
        if "prepaid_duration_months" in attributes:
            duration_in_months = attributes["prepaid_duration_months"]
            if (
                isinstance(duration_in_months, bool)
                or not isinstance(duration_in_months, int)
                or duration_in_months < 1
            ):
                raise ValidationError(
                    {
                        "attributes.prepaid_duration_months": _(
                            "A whole number of months, at least 1."
                        )
                    }
                )
            duration_field = "attributes.prepaid_duration_months"
        else:
            # Older clients send the date only: count full months from the
            # order's start, a partial month at the end counting as a full one.
            start_date = order_start_date or timezone.now().date()
            delta = relativedelta(end_date, start_date)
            duration_in_months = delta.years * 12 + delta.months
            if delta.days > 0:
                duration_in_months += 1
            duration_field = "attributes.end_date"

        # Check against every prepaid component's duration limits
        for component in prepaid_components:
            validate_prepaid_duration_against_component(
                duration_in_months, component, duration_field
            )

    def _validate_plan_for_create(self, attrs, offering):
        """
        Plan is required for CREATE orders.
        Private offerings can be created without plans.
        """
        order_type = attrs.get("type", OrderTypes.CREATE)
        plan = attrs.get("plan")

        if order_type != OrderTypes.CREATE:
            return

        # Private offerings (shared=False) can be created without plans
        if not offering.shared:
            return

        if not plan:
            raise ValidationError(
                {"plan": _("Plan is required when creating resources.")}
            )

    def _validate_order_start_date(self, attrs):
        start_date = attrs.get("start_date")
        if not start_date:
            return

        # Basic validation: must not be in the past
        if start_date < timezone.now().date():
            raise serializers.ValidationError(
                {"start_date": _("Start date cannot be in the past.")}
            )

        project: structure_models.Project = attrs["project"]

        # Validate against project's lifecycle
        if project.start_date and start_date < project.start_date:
            raise serializers.ValidationError(
                {
                    "start_date": _(
                        "Order start date cannot be earlier than the project start date (%(project_start_date)s)."
                    )
                    % {"project_start_date": project.start_date}
                }
            )

        if project.end_date and start_date > project.end_date:
            raise serializers.ValidationError(
                {
                    "start_date": _(
                        "Order start date cannot be later than the project end date (%(project_end_date)s)."
                    )
                    % {"project_end_date": project.end_date}
                }
            )


set_override(
    OrderCreateSerializer, "optional_fields", ["start_date", "error_traceback"]
)


class OrderAttachmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Order
        fields = ("attachment",)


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


# Who ResourceSuggestNameSerializer.get_fields lets suggest a name. Change the
# two together.
SUGGEST_NAME_ACCESS = access.custom(
    "Any signed-in user, for a project they can see and an offering they may order."
)


class ResourceSuggestNameSerializer(serializers.ModelSerializer):
    project = serializers.SlugRelatedField(
        queryset=structure_models.Project.objects.all(), slug_field="uuid"
    )
    offering = serializers.SlugRelatedField(
        queryset=models.Offering.objects.all(), slug_field="uuid"
    )
    plan = serializers.SlugRelatedField(
        queryset=models.Plan.objects.all(),
        slug_field="uuid",
        required=False,
        allow_null=True,
    )
    attributes = serializers.JSONField(required=False, default=dict)

    class Meta:
        model = models.Resource
        fields = ("project", "offering", "plan", "attributes")

    def get_fields(self):
        fields = super().get_fields()

        request = self.context["request"]

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        user = request.user
        fields["project"].queryset = filter_queryset_for_user(
            fields["project"].queryset, user
        )
        fields["offering"].queryset = fields[
            "offering"
        ].queryset.filter_by_ordering_availability_for_user(user)
        return fields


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


@dataclasses.dataclass
class ResourcePage:
    """What a page of resources needs about its viewer, loaded once for the page.

    Attached to every resource of the page as ``serialization_page`` by
    ``ResourceListSerializer``. Fields left as None are not loaded, and the
    serializer falls back to its per-resource lookups for them.
    """

    scopes: "utils.ResourceViewerScopes | None" = None
    role_index: dict | None = None
    usernames: dict | None = None
    requires_reconsent: dict | None = None
    period_usages: dict | None = None
    api_key_counts: dict | None = None
    option_secrets: dict | None = None


class ResourceListSerializer(serializers.ListSerializer):
    """Loads what a page of resources needs once, rather than once per row."""

    def to_representation(self, data):
        resources = list(data.all() if isinstance(data, Manager) else data)
        self.child.load_page(resources)
        return super().to_representation(resources)


class SpendingLimitUsageSerializer(serializers.Serializer):
    component_type = serializers.CharField()
    period = serializers.ChoiceField(choices=SpendingLimitPeriods.CHOICES)
    limit = serializers.FloatField()
    used = serializers.FloatField(help_text="Usage reported in the current period.")
    resets_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When the current period ends and its usage starts from zero. "
        "Null for total, which never resets.",
    )
    reached = serializers.BooleanField()


class SpendingLimitStatusSerializer(SpendingLimitUsageSerializer):
    last_reported_at = serializers.DateTimeField(
        allow_null=True, help_text="When usage of the component was last reported."
    )


class ResourceSerializer(core_serializers.SlugSerializerMixin, BaseItemSerializer):
    project_slug = serializers.ReadOnlyField(source="project.slug")
    spending_limits = SpendingLimitsField(
        read_only=True,
        help_text="Spending limits on usage-based components, per period. "
        "Changed with the set_spending_limits action.",
    )
    spending_limit_status = serializers.SerializerMethodField()
    customer_slug = serializers.ReadOnlyField(source="project.customer.slug")
    customer_abbreviation = serializers.ReadOnlyField(
        source="project.customer.abbreviation"
    )
    renewal_date = serializers.SerializerMethodField()
    offering_state = serializers.SerializerMethodField()
    offering_components = serializers.SerializerMethodField()
    has_api_keys = serializers.SerializerMethodField(
        help_text="Whether the resource owns any API keys, so the portal can offer "
        "key management without knowing which backend serves the resource."
    )
    api_key_counts = serializers.SerializerMethodField(
        help_text="How many keys the resource has in each state, deleted ones "
        "left out, as {state: count}. States with no keys are absent."
    )
    offering_account_settings = serializers.SerializerMethodField()
    option_secrets = serializers.SerializerMethodField(
        help_text=OPTION_SECRETS_HELP_TEXT
    )
    # Declared explicitly (rather than auto-derived from the model CharField) so
    # the blank state — "" when no restriction is active — is surfaced in the
    # OpenAPI schema as a BlankEnum member. Without allow_blank the generated
    # enum is only {paused, downscaled}, and SDK clients raise
    # (ValueError: '' is not a valid UsageLimitRestrictionEnum) on the empty
    # string the API returns for every unrestricted resource (WAL-10158).
    usage_limit_restriction = serializers.ChoiceField(
        choices=UsageLimitAction.FLAG_CHOICES,
        read_only=True,
        allow_blank=True,
        help_text=(
            "Which restriction (paused or downscaled) was automatically applied "
            "because reported usage reached a component limit. Empty when no such "
            "restriction is active. Used so the automatic lift never clears a "
            "restriction that was set for another reason."
        ),
    )

    class Meta(BaseItemSerializer.Meta):
        model = models.Resource
        fields = BaseItemSerializer.Meta.fields + (
            "url",
            "scope",
            "description",
            "state",
            "resource_uuid",
            "backend_id",
            "effective_id",
            "resource_type",
            "project",
            "project_uuid",
            "project_name",
            "project_description",
            "project_start_date",
            "project_end_date",
            "project_effective_end_date",
            "resource_effective_end_date",
            "project_is_in_grace_period",
            "is_in_grace_period",
            "grace_period_end_date",
            "project_end_date_requested_by",
            "customer_uuid",
            "customer_name",
            "offering_uuid",
            "offering_name",
            "offering_slug",
            "parent_offering_uuid",
            "parent_offering_name",
            "parent_offering_slug",
            "offering_backend_id",
            "parent_uuid",
            "parent_name",
            "backend_metadata",
            "is_usage_based",
            "is_limit_based",
            "name",
            "slug",
            "current_usages",
            "can_terminate",
            "report",
            "end_date",
            "end_date_requested_by",
            "end_date_updated_at",
            "terminated_at",
            "username",
            "limit_usage",
            "prepaid_total_component_types",
            "downscaled",
            "restrict_member_access",
            "paused",
            "usage_limit_restriction",
            "usage_limit_resumes_at",
            "spending_limits",
            "spending_limit_status",
            "endpoints",
            "error_message",
            "error_traceback",
            "options",
            "available_actions",
            "last_sync",
            "order_in_progress",
            "creation_order",
            "service_settings_uuid",
            "project_slug",
            "customer_slug",
            "customer_abbreviation",
            "user_requires_reconsent",
            "renewal_date",
            "offering_state",
            "offering_components",
            "has_api_keys",
            "api_key_counts",
            "offering_account_settings",
            "display_limits",
            "option_secrets",
        )
        read_only_fields = (
            "backend_metadata",
            "has_api_keys",
            "api_key_counts",
            "scope",
            "current_usages",
            "backend_id",
            "effective_id",
            "report",
            "description",
            "limit_usage",
            "end_date_requested_by",
            "end_date_updated_at",
            "terminated_at",
            "error_message",
            "error_traceback",
            "options",
            "restrict_member_access",
            "last_sync",
            "project_slug",
            "customer_slug",
            "customer_abbreviation",
            "offering_components",
            "usage_limit_resumes_at",
        )
        view_name = "marketplace-resource-detail"
        list_serializer_class = ResourceListSerializer
        extra_kwargs = dict(
            **BaseItemSerializer.Meta.extra_kwargs,
            url={"lookup_field": "uuid"},
            end_date_requested_by={"lookup_field": "uuid", "view_name": "user-detail"},
        )

    @staticmethod
    def eager_load(queryset):
        """The relations the fields of this serializer read, for a list."""
        orders = OrderDetailsSerializer.eager_load(models.Order.objects.all())
        return (
            queryset.select_related(
                "offering",
                "offering__category",
                "offering__customer__serviceprovider",
                "offering__parent",
                "project",
                "project__customer",
                "plan",
                "plan__offering",
                "parent",
            )
            .prefetch_related(
                # offering_components and the billing mode behind
                # is_usage_based, is_limit_based and renewal_date.
                "offering__components",
                "endpoints",
                # creation_order and order_in_progress (see the model).
                Prefetch(
                    "order_set",
                    queryset=orders.filter(type=OrderTypes.CREATE),
                    to_attr="prefetched_create_orders",
                ),
                Prefetch(
                    "order_set",
                    queryset=orders.filter(state__in=OrderStates.PENDING_STATES),
                    to_attr="prefetched_pending_orders",
                ),
            )
            .annotate(
                # One subquery rather than an api_keys.exists() per row.
                has_api_keys_annotation=Exists(
                    models.ResourceApiKey.objects.filter(resource=OuterRef("pk"))
                )
            )
        )

    def load_page(self, resources: list[models.Resource]) -> None:
        """Answer the per-row viewer questions for a whole page at once."""
        if not resources:
            return
        fields = self.fields
        if "order_in_progress" in fields or "creation_order" in fields:
            OrderDetailsSerializer.load_page(
                [
                    order
                    for resource in resources
                    for attr in (
                        "prefetched_create_orders",
                        "prefetched_pending_orders",
                    )
                    for order in getattr(resource, attr, None) or []
                ]
            )

        page = ResourcePage()
        if "limit_usage" in fields:
            page.period_usages = utils.load_current_period_usages(resources)
        if "api_key_counts" in fields:
            page.api_key_counts = self._load_api_key_counts(resources)
        if "option_secrets" in fields:
            page.option_secrets = network_options.load_secret_statuses(
                (resource.id, resource.offering) for resource in resources
            )
        for resource in resources:
            resource.serialization_page = page

        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return

        offering_ids = {resource.offering_id for resource in resources}
        if not (user.is_staff or user.is_support):
            page.scopes = utils.ResourceViewerScopes(
                user, [resource.id for resource in resources]
            )
            if "can_terminate" in fields:
                page.role_index = build_role_index(
                    user,
                    [
                        (PermissionEnum.TERMINATE_RESOURCE, scope)
                        for resource in resources
                        for scope in (
                            resource.project,
                            resource.project.customer,
                            resource.offering.customer,
                        )
                    ],
                )
        if "username" in fields:
            page.usernames = dict(
                models.OfferingUser.objects.filter(
                    user=user, offering_id__in=offering_ids
                ).values_list("offering_id", "username")
            )
        if "user_requires_reconsent" in fields:
            page.requires_reconsent = self._load_requires_reconsent(
                user,
                {resource.offering_id: resource.offering for resource in resources},
            )

    @staticmethod
    def _load_api_key_counts(resources) -> dict[int, dict[str, int]]:
        """``get_api_key_counts`` for a page of resources, in one query."""
        counts = models.ResourceApiKey.objects.filter(
            resource__in=resources
        ).state_counts()
        return {resource.id: counts.get(resource.id, {}) for resource in resources}

    @staticmethod
    def _load_requires_reconsent(user, offerings) -> dict:
        """``get_user_requires_reconsent`` for many offerings, by offering id."""
        if not config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
            return {}
        if user.is_staff or user.is_support:
            return {}
        candidates = [
            offering_id
            for offering_id, offering in offerings.items()
            if offering.plugin_options.get(
                "service_provider_can_create_offering_user", False
            )
        ]
        active_tos = {
            tos.offering_id: tos
            for tos in models.OfferingTermsOfService.objects.filter(
                offering_id__in=candidates, is_active=True
            )
        }
        consents = {}
        for consent in models.UserOfferingConsent.objects.filter(
            user=user, offering_id__in=list(active_tos), revocation_date__isnull=True
        ):
            # The default ordering puts the consent .first() would pick first.
            consents.setdefault(consent.offering_id, consent)
        result = {}
        for offering_id, tos in active_tos.items():
            consent = consents.get(offering_id)
            if consent is None:
                result[offering_id] = True
            else:
                result[offering_id] = (
                    tos.requires_reconsent and consent.version != tos.version
                )
        return result

    def _page(self, resource) -> ResourcePage | None:
        return getattr(resource, "serialization_page", None)

    state = serializers.SerializerMethodField()
    scope = core_serializers.GenericRelatedField(read_only=True)
    resource_uuid = serializers.UUIDField(
        read_only=True, source="backend_uuid", allow_null=True
    )
    resource_type = serializers.ReadOnlyField(source="backend_type")
    service_settings_uuid = serializers.UUIDField(
        read_only=True, source="scope.service_settings.uuid"
    )
    project = serializers.HyperlinkedRelatedField(
        lookup_field="uuid",
        view_name="project-detail",
        read_only=True,
    )
    project_uuid = serializers.UUIDField(read_only=True, source="project.uuid")
    project_name = serializers.ReadOnlyField(source="project.name")
    project_start_date = serializers.ReadOnlyField(source="project.start_date")
    project_end_date = serializers.ReadOnlyField(source="project.end_date")
    project_effective_end_date = serializers.DateField(
        read_only=True,
        allow_null=True,
        source="project.end_date_with_grace",
        help_text="Effective project end date including grace period. After this date, resources are terminated, except resources of offerings that disable the grace period — those are terminated on the raw project end date.",
    )
    resource_effective_end_date = serializers.DateField(
        read_only=True,
        allow_null=True,
        source="effective_end_date",
        help_text="The date this resource is scheduled to terminate: the earliest "
        "of its own end date and the project end date, each plus the grace "
        "length the offering resolves. Unset offering grace keeps a resource "
        "end date as a hard stop and inherits the project grace. "
        "grace_period_days 0, and disable_grace_period, use the raw project "
        "end date.",
    )
    project_is_in_grace_period = serializers.BooleanField(
        read_only=True,
        source="project.is_in_grace_period",
        help_text="True if the project is past its end date but still within "
        "the organization and project grace period. This is the project clock. "
        "is_in_grace_period is the clock this resource's offering resolves.",
    )
    is_in_grace_period = serializers.BooleanField(
        read_only=True,
        help_text="True when this resource is past a raw end date and still "
        "within the grace period its offering resolves. Independent of whether "
        "the resource is paused.",
    )
    grace_period_end_date = serializers.DateField(
        read_only=True,
        allow_null=True,
        help_text="The last day of this resource's grace window. Empty when "
        "the offering gives it no grace period.",
    )
    project_end_date_requested_by = serializers.HyperlinkedRelatedField(
        source="project.end_date_requested_by",
        lookup_field="uuid",
        view_name="user-detail",
        read_only=True,
        allow_null=True,
    )
    project_description = serializers.ReadOnlyField(source="project.description")
    customer_name = serializers.ReadOnlyField(source="project.customer.name")
    customer_uuid = serializers.UUIDField(
        read_only=True, source="project.customer.uuid"
    )
    offering_uuid = serializers.UUIDField(read_only=True, source="offering.uuid")
    offering_name = serializers.ReadOnlyField(source="offering.name")
    offering_slug = serializers.ReadOnlyField(source="offering.slug")
    offering_backend_id = serializers.ReadOnlyField(source="offering.backend_id")
    parent_offering_uuid = serializers.UUIDField(
        read_only=True, source="offering.parent.uuid"
    )
    parent_offering_name = serializers.ReadOnlyField(source="offering.parent.name")
    parent_uuid = serializers.UUIDField(read_only=True, source="parent.uuid")
    parent_name = serializers.ReadOnlyField(source="parent.name")
    parent_offering_slug = serializers.ReadOnlyField(source="parent.slug")
    # If resource is usage-based, frontend would render button to show and report usage
    is_usage_based = serializers.ReadOnlyField(
        help_text="Returns True if the resource bills any component by usage under its plan.",
    )
    is_limit_based = serializers.ReadOnlyField(
        help_text="Returns True if the resource bills any component on user-adjustable limits under its plan.",
    )
    can_terminate = serializers.SerializerMethodField()
    report = ResourceReportField(read_only=True)
    username = serializers.SerializerMethodField()
    limit_usage = serializers.SerializerMethodField(
        help_text="Dictionary mapping limit-based component types to their consumed usage. "
        "Sums the ComponentUsage rows of the component's current period (the monthly "
        "billing period unless the component defines a longer limit_period), i.e. the "
        "period's high-watermark rather than the instantaneous current_usages value."
    )
    prepaid_total_component_types = serializers.SerializerMethodField(
        help_text="Component types whose limit_usage covers the whole subscription, "
        "so the UI shows their limit as the monthly limit times the months ordered. "
        "Empty unless the offering shows prepaid limits as a total "
        "(display_prepaid_limits_as_total)."
    )
    endpoints = NestedEndpointSerializer(many=True, read_only=True)
    available_actions = serializers.SerializerMethodField()
    limits = serializers.SerializerMethodField()
    display_limits = serializers.SerializerMethodField(
        help_text=_(
            "Resource option values shown as the limits of usage-based components. "
            "Display only: not stored in limits, billed or enforced."
        )
    )
    attributes = serializers.SerializerMethodField()
    current_usages = serializers.SerializerMethodField(
        help_text="Dictionary mapping component types to their latest reported usage amounts."
    )
    order_in_progress = serializers.SerializerMethodField(allow_null=True)
    creation_order = serializers.SerializerMethodField(allow_null=True)
    backend_metadata = serializers.SerializerMethodField()
    user_requires_reconsent = serializers.SerializerMethodField()

    def get_can_terminate(self, resource) -> bool:
        view = self.context["view"]
        page = self._page(resource)
        try:
            permissions.user_can_terminate_resource(
                view.request,
                view,
                resource,
                role_index=page.role_index if page else None,
            )
        except APIException:
            return False
        except ObjectDoesNotExist:
            return False
        validator = core_validators.StateValidator(
            ResourceStates.OK, ResourceStates.ERRED
        )
        try:
            validator(resource)
        except APIException:
            return False

        try:
            structure_utils.check_customer_blocked_or_archived(resource.project)
        except ValidationError:
            return False

        return not check_pending_order_exists(resource)

    def get_username(self, resource) -> str | None:
        page = self._page(resource)
        if page and page.usernames is not None:
            return page.usernames.get(resource.offering_id)
        user = self.context["request"].user
        offering_user = models.OfferingUser.objects.filter(
            offering=resource.offering, user=user
        ).first()
        if offering_user:
            return offering_user.username

    @extend_schema_field(
        serializers.DictField(
            child=serializers.FloatField(),
            help_text="Dictionary mapping limit-based component types to their consumed usage. "
            "For monthly periods, maps from current_usages; for longer periods, aggregates historical usage.",
        )
    )
    def get_limit_usage(self, resource: models.Resource) -> dict[str, float]:
        """
        Calculates and returns the consumption of limit-based components.
        Delegates to `get_current_period_usage`, which sums the `ComponentUsage`
        rows of each component's current period (monthly by default, or the
        component's own `limit_period` for quarterly/annual/total). This is the
        period high-watermark, shared with SLURM QoS policy enforcement — not the
        instantaneous `current_usages` value (which may be lower after usage
        drops mid-period).

        An offering with `display_prepaid_limits_as_total` also gets the usage
        of its prepaid components over the whole subscription, to set against
        the total limit the portal then shows.
        """
        if not resource.plan:
            return {}

        page = self._page(resource)
        usages = (
            page.period_usages.get(resource.id)
            if page and page.period_usages is not None
            else None
        )
        result = {}
        if resource.is_limit_based:
            result = utils.get_current_period_usage(resource, usages=usages)
        if utils.shows_prepaid_limits_as_total(resource.offering):
            result.update(utils.get_prepaid_total_usage(resource, usages=usages))
        return result

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_prepaid_total_component_types(self, resource: models.Resource) -> list[str]:
        if not resource.plan or not utils.shows_prepaid_limits_as_total(
            resource.offering
        ):
            return []
        return sorted(utils.get_prepaid_total_types(resource))

    def get_available_actions(self, resource: models.Resource) -> list[str]:
        return plugins.manager.get_available_resource_actions(resource)

    def get_limits(self, resource: models.Resource) -> dict[str, float]:
        # float, not int: a component may allow fractional limits, and the
        # annotation is what the generated clients are typed from.
        return resource.limits

    @extend_schema_field(SpendingLimitStatusSerializer(many=True))
    def get_spending_limit_status(self, resource: models.Resource):
        """Each spending limit with its usage so far, reset time and whether it is reached."""
        return SpendingLimitStatusSerializer(
            spending_limits.get_status(resource), many=True
        ).data

    def get_display_limits(self, resource: models.Resource) -> dict[str, float]:
        # Kept out of limits: clients read limits as the stored quantities
        # and send them back or compare them with a backend's (see display_limits).
        shown = display_limits.get_display_limits(
            resource.offering.resource_options, resource.options
        )
        if not shown:
            return {}
        stored = resource.limits or {}
        plan = resource.plan
        billed = {}
        if plan and plan.billing_mode in billing_mode.OVERRIDING_BILLING_MODES:
            # A plan may bill a component stored as usage-based by limit;
            # what it holds then is a quantity, not a quota to show.
            # resolve_for_resource reuses the prefetched offering components.
            billed = billing_mode.resolve_for_resource(resource).limit_components
        return {
            key: value
            for key, value in shown.items()
            if key not in billed and key not in stored
        }

    def get_attributes(self, resource: models.Resource) -> dict:
        return resource.safe_attributes

    @extend_schema_field(
        serializers.DictField(
            child=serializers.FloatField(),
            help_text="Dictionary mapping component types to their latest reported usage amounts.",
        )
    )
    def get_current_usages(self, resource: models.Resource) -> dict[str, float]:
        return resource.current_usages

    @extend_schema_field(BackendMetadataSerializer)
    def get_backend_metadata(self, resource: models.Resource):
        return resource.backend_metadata

    @extend_schema_field(OfferingAccountSettingsSerializer)
    def get_offering_account_settings(self, resource: models.Resource):
        return resource.offering.account_settings

    @extend_schema_field(serializers.DictField(child=serializers.IntegerField()))
    def get_api_key_counts(self, resource: models.Resource) -> dict[str, int]:
        page = self._page(resource)
        if page and page.api_key_counts is not None:
            return page.api_key_counts.get(resource.id, {})
        return self._load_api_key_counts([resource])[resource.id]

    @extend_schema_field(
        serializers.DictField(child=ResourceOptionSecretStatusSerializer())
    )
    def get_option_secrets(self, resource: models.Resource):
        page = getattr(resource, "serialization_page", None)
        if page and page.option_secrets is not None:
            statuses = page.option_secrets.get(resource.id, {})
        else:
            statuses = network_options.secret_statuses(resource)
        return serialize_secret_statuses(statuses)

    def get_has_api_keys(self, resource: models.Resource) -> bool:
        # ConsumerResourceViewSet annotates this, so listing resources costs one
        # subquery instead of a query per row. The fallback is required rather than
        # defensive: this serializer is also instantiated on un-annotated instances
        # (marketplace_script tasks, action responses), where the attribute is absent.
        annotated = getattr(resource, "has_api_keys_annotation", None)
        if annotated is not None:
            return annotated
        return resource.api_keys.exists()

    def get_user_requires_reconsent(self, resource: models.Resource) -> bool:
        """Check if the current user needs to re-consent for this resource's offering."""
        page = self._page(resource)
        if page and page.requires_reconsent is not None:
            return page.requires_reconsent.get(resource.offering_id, False)

        if not config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
            return False

        request = self.context.get("request")
        if not request or not request.user or request.user.is_anonymous:
            return False

        user = request.user
        offering = resource.offering

        if (
            user.is_staff
            or user.is_support
            or not offering.plugin_options.get(
                "service_provider_can_create_offering_user", False
            )
            or not offering.has_terms_of_service()
        ):
            return False

        consent = models.UserOfferingConsent.objects.filter(
            user=user,
            offering=offering,
            revocation_date__isnull=True,
        ).first()

        if not consent:
            return True

        # Check if active ToS requires reconsent AND user's version is outdated
        active_tos = offering.terms_of_service_configs.filter(is_active=True).first()

        if not active_tos or not active_tos.requires_reconsent:
            return False

        return consent.version != active_tos.version

    @extend_schema_field(OrderDetailsSerializer)
    def get_order_in_progress(self, resource: models.Resource):
        if not self._user_can_see_order_workflow(resource):
            return None
        if resource.order_in_progress:
            return OrderDetailsSerializer(
                instance=resource.order_in_progress, context=self.context
            ).data

    @extend_schema_field(OrderDetailsSerializer)
    def get_creation_order(self, resource: models.Resource):
        if not self._user_can_see_order_workflow(resource):
            return None
        if resource.creation_order:
            return OrderDetailsSerializer(
                instance=resource.creation_order, context=self.context
            ).data

    def _user_can_see_order_workflow(self, resource: models.Resource) -> bool:
        request = self.context.get("request")
        if not request or getattr(request, "user", None) is None:
            return True
        page = self._page(resource)
        return utils.user_can_see_resource_order_workflow(
            request.user, resource, page.scopes if page else None
        )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not self._user_can_see_order_workflow(instance):
            for hidden in ("project_description",):
                data.pop(hidden, None)
        request = self.context.get("request")
        page = self._page(instance)
        if request and utils.is_resource_project_only_viewer(
            getattr(request, "user", None), instance, page.scopes if page else None
        ):
            for hidden in utils.RESOURCE_PROJECT_ONLY_HIDDEN_FIELDS:
                data.pop(hidden, None)
        if instance.project_id in self._read_only_only_project_ids():
            for hidden in self.READ_ONLY_GRANT_HIDDEN_FIELDS:
                data.pop(hidden, None)
            for order_field in ("creation_order", "order_in_progress"):
                if order_field in data:
                    data[order_field] = None
        return data

    # Backend details withheld from a reader whose only access to the
    # resource's project is a read-only grant (a call manager following what
    # the call allocated): providers put access instructions in ``report``,
    # ``attributes`` can carry user data, and the rest describes the backend.
    # The orders (``creation_order``, ``order_in_progress``) carry their cost
    # and are nulled for the same readers.
    READ_ONLY_GRANT_HIDDEN_FIELDS = (
        "report",
        "backend_metadata",
        "options",
        "attributes",
        "endpoints",
        "error_traceback",
    )

    def _read_only_only_project_ids(self) -> set:
        """Ids of the projects the requesting user reads solely through a
        read-only grant. Computed once per serializer tree; empty unless the
        view is serving one of the actions it opened to such grants."""
        cache_key = "read_only_only_resource_project_ids"
        if cache_key in self.context:
            return self.context[cache_key]
        request = self.context.get("request")
        view = self.context.get("view")
        hidden = set()
        if request is not None and is_read_only_project_action(view):
            hidden = get_read_only_only_project_ids(getattr(request, "user", None))
        self.context[cache_key] = hidden
        return hidden

    def get_state(self, resource: models.Resource) -> ResourceStatesType:
        return resource.get_state_display()

    @extend_schema_field(serializers.ChoiceField(choices=OfferingStates.VALUES))
    def get_offering_state(self, resource: models.Resource):
        return resource.offering.get_state_display()

    @extend_schema_field(OfferingComponentSerializer(many=True))
    def get_offering_components(self, resource: models.Resource):
        """
        Get offering components with their billing type and limit period.

        Returns:
            list: List of offering components for the resource's offering
        """
        if not resource.offering_id:
            return []

        components = resource.offering.components.all()
        return OfferingComponentSerializer(
            components, many=True, context=self.context
        ).data

    def get_fields(self):
        fields = super().get_fields()
        if "attributes" in fields:
            fields["attributes"] = serializers.SerializerMethodField()

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        request = self.context["request"]
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        # error_traceback may contain stack frames, file paths, internal
        # state — staff/support only. Mirrors the OrderDetailsSerializer
        # convention.
        user = getattr(request, "user", None)
        if (
            not user or user.is_anonymous or not (user.is_staff or user.is_support)
        ) and "error_traceback" in fields:
            del fields["error_traceback"]

        keys = request.query_params.getlist(self.FIELDS_PARAM_NAME)
        for key in ("order_in_progress", "creation_order"):
            if keys and key not in keys and key in fields:
                del fields[key]
        return fields

    @extend_schema_field(
        serializers.DictField(child=serializers.DateField(), allow_null=True)
    )
    def get_renewal_date(self, resource: models.Resource):
        """
        Calculate renewal dates for all limit-based components in the resource's offering.

        Returns a dictionary mapping component types to their next renewal dates.
        The renewal date is the first day of the month when the next invoice item
        for each component would be created by the billing service.

        Returns:
            dict: Mapping of component_type -> renewal_date for limit-based components
            None: If no limit-based components exist
        """
        # Check if resource has an offering with limit-based components
        if not resource.offering_id:
            return None

        # Resolve through the resource's plan: a usage plan has no renewal dates
        # for the builtin components even though they are stored as LIMIT.
        limit_components_data = [
            (effective.type, effective.limit_period)
            for effective in billing_mode.resolve_for_resource(
                resource
            ).components.values()
            if effective.billing_type == BillingTypes.LIMIT and effective.limit_period
        ]

        if not limit_components_data:
            return None

        # Calculate renewal date for each component using the fetched data
        renewal_dates = {}

        for component_type, limit_period in limit_components_data:
            renewal_date = self._calculate_renewal_date_for_period(limit_period)
            if renewal_date:
                renewal_dates[component_type] = renewal_date

        return renewal_dates

    def _calculate_renewal_date_for_period(self, limit_period):
        """
        Calculate the next renewal date for a specific limit period.

        Args:
            limit_period: The billing period (MONTH, QUARTERLY, ANNUAL, TOTAL)

        Returns:
            date: Next renewal date, or None for TOTAL periods
        """
        now = timezone.now().date()
        if limit_period == LimitPeriods.MONTH:
            # Monthly billing: next month's first day
            return (now + relativedelta(months=1)).replace(day=1)

        elif limit_period == LimitPeriods.QUARTERLY:
            # Quarterly billing: first day of next quarter
            # Quarters start in January, April, July, October
            current_quarter = ((now.month - 1) // 3) + 1
            if current_quarter == 4:
                # Q4 -> Q1 next year
                return datetime.date(now.year + 1, 1, 1)
            else:
                # Move to next quarter
                next_quarter_month = current_quarter * 3 + 1
                return datetime.date(now.year, next_quarter_month, 1)

        elif limit_period == LimitPeriods.ANNUAL:
            # Annual billing: first day of next year
            return datetime.date(now.year + 1, 1, 1)

        elif limit_period == LimitPeriods.TOTAL:
            # No renewal for total limits
            return None
        else:
            return None


class OrderUUIDSerializer(serializers.Serializer):
    order_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the created or updated order"
    )


class ResourceReallocateLimitsResponseSerializer(serializers.Serializer):
    source_order_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the source order for limit reallocation"
    )
    target_order_uuids = serializers.ListField(
        child=serializers.UUIDField(),
        read_only=True,
        help_text="List of UUIDs for target orders receiving the reallocated limits",
    )


class ResourceSwitchPlanSerializer(serializers.HyperlinkedModelSerializer):
    class Meta:
        model = models.Resource
        fields = ("plan",)

    plan = PublicPlanField(
        lookup_field="uuid",
        lookup_url_kwarg="plan_uuid",
        view_name="marketplace-public-offering-plan-detail",
        queryset=models.Plan.objects.all(),
        required=True,
    )

    def validate(self, attrs):
        plan: models.Plan = attrs["plan"]
        resource: models.Resource = self.context["view"].get_object()

        if plan.offering != resource.offering:
            raise rf_exceptions.ValidationError(
                {"plan": _("Plan is not available for this offering.")}
            )

        validate_plan(plan)

        if plan.unit != resource.plan.unit:
            raise rf_exceptions.ValidationError(
                {"plan": _("Billing period of new plan must match the old one.")}
            )

        self._validate_limits_for_target_plan(resource, plan)

        return attrs

    @staticmethod
    def _validate_limits_for_target_plan(resource, plan):
        """A limit plan bills the resource's current limits from the switch.

        A resource created under a usage plan may carry no limits at all,
        so the switch is refused until the provider has set quotas.
        """
        target = billing_mode.resolve_plan(plan)
        current = billing_mode.resolve_for_resource(resource)
        newly_limited = target.limit_types - current.limit_types
        if not newly_limited:
            return
        limit_plan_validator = plugins.manager.get_limit_plan_validator(
            plan.offering.type
        )
        if limit_plan_validator is None:
            return
        try:
            limit_plan_validator(resource.limits or {})
        except rf_exceptions.ValidationError as e:
            raise rf_exceptions.ValidationError(
                {
                    "plan": _(
                        "The selected plan bills the resource limits, but the "
                        "current limits are incomplete (%s). Ask the service "
                        "provider to set quotas before switching."
                    )
                    % "; ".join(str(m) for m in e.detail)
                }
            )


class ResourceUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Resource
        fields = (
            "name",
            "description",
            "end_date",
        )

    def validate_end_date(self, end_date):
        """
        Comprehensive validation for the end_date field.

        This method layers validation checks:
        1. It first enforces the strict rule that prepaid resources cannot have their
           end_date modified directly via this serializer.
        2. If that passes, it calls the generic utility function to validate against
           offering-specific rules defined in plugin_options.
        """
        # We need the resource instance to perform validation.
        # If it's not available (e.g., on create, though this is an update serializer),
        # we can't perform these checks.
        if not self.instance:
            return end_date

        # Editing a resource does not reach its end date: that takes the
        # permission set_end_date checks, on either side, and everyone else
        # asks through an end date change request.
        if end_date != self.instance.end_date and not has_permission_on_any_source(
            self.context["request"],
            PermissionEnum.SET_RESOURCE_END_DATE,
            self.instance,
            ["project.customer", "project", "offering.customer", "offering"],
        ):
            raise PermissionDenied(
                _("You do not have permission to change the end date of this resource.")
            )

        if not end_date:
            return end_date  # Allowing end_date to be cleared is valid

        if end_date < timezone.datetime.today().date():
            raise serializers.ValidationError(
                _("End date cannot be earlier than the current date.")
            )

        resource: models.Resource = self.instance

        if resource and resource.offering.components.filter(is_prepaid=True).exists():
            # Check if the end_date is actually being changed.
            # No error if the user submits the same end_date.
            if resource.end_date != end_date:
                raise serializers.ValidationError(
                    _(
                        "Direct modification of the end date is not allowed for prepaid resources. "
                        "Please use the 'renew' action to extend the subscription."
                    )
                )

        # The utility function handles all other cases (max offset, required date, etc.)
        # Termination offsets are measured from the creation order's start_date
        # when provisioning was delayed, same as at order creation time.
        creation_order = resource.creation_order
        end_date = validate_end_date(
            offering=resource.offering,
            created_date=resource.created.date(),
            end_date=end_date,
            start_date=creation_order.start_date if creation_order else None,
            project_end_date=resource.project.end_date if resource.project else None,
        )
        return end_date

    def save(self, **kwargs):
        """
        Custom save method to handle setting the 'end_date_requested_by' field
        and logging correctly.

        This method relies on the `validate_end_date` to have already performed
        all necessary checks. It only handles the database update.
        """
        resource = cast(models.Resource, self.instance)
        user = self.context["request"].user

        # Get values from validated_data, which has passed all checks.
        new_name = self.validated_data.get("name", resource.name)
        new_description = self.validated_data.get("description", resource.description)
        new_end_date = self.validated_data.get("end_date")

        updated_fields = []
        if resource.name != new_name:
            resource.name = new_name
            updated_fields.append("name")

        if resource.description != new_description:
            resource.description = new_description
            updated_fields.append("description")

        if resource.end_date != new_end_date:
            resource.end_date = new_end_date
            resource.end_date_requested_by = user
            updated_fields.extend(["end_date", "end_date_requested_by"])
            # Log the event only if the date actually changed.
            log.log_resource_end_date_has_been_updated(resource, user)

        if updated_fields:
            resource.save(update_fields=updated_fields)

        return resource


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


MAX_RENEWAL_MONTHS = (
    600  # 50-year hard cap; per-component max_renewal_duration governs normal cases
)


class ResourceRenewSerializer(serializers.Serializer):
    """
    Serializer for validating the payload of a prepaid resource renewal action.
    """

    extension_months = serializers.IntegerField(
        min_value=1,
        max_value=MAX_RENEWAL_MONTHS,
        help_text=_("Number of months to extend the subscription by."),
    )
    limits = LimitsField(
        required=False,
        help_text=_(
            "Optional new limits for the resource; components left out keep "
            "their current limits. A raised prepaid limit is also charged for "
            "the rest of the current term. A renewal that only lowers limits "
            "gets no credit; if the offering's renewal_limit_decrease_policy is "
            "stretch_paid_term, the value already paid for the rest of the term "
            "is spread over the lower limits and the extension starts when it "
            "runs out."
        ),
    )
    request_comment = serializers.CharField(
        max_length=255,
        required=False,
        allow_blank=True,
        help_text=_("Optional comment for the renewal request."),
    )
    attachment = serializers.FileField(
        required=False,
        help_text=_("Optional PDF attachment for the renewal request."),
    )

    def validate(self, attrs):
        """
        Ensure the resource is a renewable prepaid resource and validate renewal
        duration constraints from the offering component.
        """
        resource: models.Resource = self.context["resource"]
        prepaid_components = resource.offering.components.filter(is_prepaid=True)
        if not prepaid_components.exists():
            raise serializers.ValidationError(
                _("This action is only available for prepaid resources.")
            )
        extension_months = attrs.get("extension_months")
        if extension_months is not None:
            for component in prepaid_components:
                _validate_renewal_duration_against_component(
                    extension_months, component, "extension_months"
                )
        return attrs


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
    quantity = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        allow_null=True,
        help_text=_("For a prepaid line, the units charged: limit x months."),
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


class ResourceEndDateUpdateMixin:
    """Write the end date and who set it, and nothing else.

    A full save would write back every field of the resource as the view loaded
    it, undoing whatever a concurrent request, such as the agent reporting the
    resource OK, changed in between.
    """

    def update(self, instance, validated_data):
        update_fields = ["end_date_requested_by"]
        if "end_date" in validated_data:
            instance.end_date = validated_data["end_date"]
            update_fields.append("end_date")
        instance.end_date_requested_by = self.context["request"].user
        instance.save(update_fields=update_fields)
        return instance


class ResourceEndDateByProviderSerializer(
    ResourceEndDateUpdateMixin, serializers.ModelSerializer
):
    """Deprecated: Use ResourceEndDateSerializer instead."""

    class Meta:
        model = models.Resource
        fields = ("end_date",)

    def validate_end_date(self, end_date):
        if not end_date:
            return
        invoice_threshold = timezone.datetime.today() - datetime.timedelta(days=90)
        if InvoiceItem.objects.filter(
            invoice__created__gt=invoice_threshold, resource=self.instance
        ).exists():
            raise serializers.ValidationError(
                _(
                    "Service provider can not set end date of the resource which has been used for the last 90 days."
                )
            )

        min_end_date = timezone.datetime.today() + datetime.timedelta(days=7)
        if end_date < min_end_date.date():
            raise serializers.ValidationError(
                _("Please set at least 7 days in advance.")
            )
        return end_date


class ResourceEndDateSerializer(
    ResourceEndDateUpdateMixin, serializers.ModelSerializer
):
    """Direct end-date write for holders of SET_RESOURCE_END_DATE.

    A set date uses the same bounds as resource PATCH and end-date change
    request approval (not before today, not after the project end date, within
    the offering termination limits). Clearing the date stays allowed. There is
    no minimum lead time: the 7-day rule belongs only to the deprecated
    provider serializer.
    """

    class Meta:
        model = models.Resource
        fields = ("end_date",)

    def validate(self, attrs):
        end_date = attrs.get("end_date")
        if end_date and self.instance:
            utils.validate_end_date_for_resource(self.instance, end_date)
        return attrs


class ResourceBackendMetadataSerializer(serializers.ModelSerializer):
    backend_metadata = serializers.JSONField(required=True)

    class Meta:
        model = models.Resource
        fields = ("backend_metadata",)


class ComponentDailyUsageItemSerializer(serializers.Serializer):
    type = serializers.CharField(help_text="Type of the usage-based component")
    date = serializers.DateField(help_text="UTC date the amount was used on")
    amount = serializers.DecimalField(
        decimal_places=2,
        max_digits=20,
        min_value=0,
        help_text="Usage on that date. Replaces the amount reported for it before.",
    )


def format_estimated_cost(cost: Decimal) -> str:
    """A key's estimated cost, formatted as the totals' estimated_cost is."""
    return serializers.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
    ).to_representation(cost)


class ResourceApiKeyStatusSerializer(serializers.ModelSerializer):
    """Non-secret view of a resource API key — safe for listing/polling."""

    # Per-key governance fields. On an offering whose backend does not support it
    # they are always null, so the portal offers neither the fields nor the
    # actions that set them. The assignee is not among them: reveal still honours
    # an assignee set while governance was on, so the portal has to see whose
    # key it is.
    MANAGED_FIELDS = (
        "limits",
        "spending_limits",
        "spending_limit_status",
        "allowed_models",
        "effective_models",
        "current_usages",
        "usage_period",
        "estimated_cost",
        "paused_by_limit",
        "limit_resumes_at",
    )

    resource_uuid = serializers.ReadOnlyField(source="resource.uuid")
    # Context for a list that spans resources, such as a provider's keys
    # across its offerings.
    resource_name = serializers.ReadOnlyField(source="resource.name")
    offering_uuid = serializers.ReadOnlyField(source="resource.offering.uuid")
    offering_name = serializers.ReadOnlyField(source="resource.offering.name")
    customer_uuid = serializers.ReadOnlyField(
        source="resource.project.customer.uuid",
        help_text="The consuming organization.",
    )
    customer_name = serializers.ReadOnlyField(
        source="resource.project.customer.name",
        help_text="The consuming organization.",
    )
    project_uuid = serializers.ReadOnlyField(source="resource.project.uuid")
    project_name = serializers.ReadOnlyField(source="resource.project.name")
    # What a list across resources needs to show a key's usage against its
    # limits as the resource's own API keys tab does: the plan picks the
    # components, and the resource's limits cap every key of it.
    resource_plan_uuid = serializers.ReadOnlyField(
        source="resource.plan.uuid", allow_null=True
    )
    resource_spending_limits = SpendingLimitsField(
        source="resource.spending_limits",
        read_only=True,
        help_text="The resource's spending limits, per component and period, "
        "which cap every key of the resource.",
    )
    # The agent's reconciliation pass finds keys by listing, so unlike a command
    # it has nothing carrying the resource's backend id — and it needs one to talk
    # to the backend.
    resource_backend_id = serializers.ReadOnlyField(source="resource.backend_id")
    user_uuid = serializers.ReadOnlyField(source="user.uuid", allow_null=True)
    user_full_name = serializers.ReadOnlyField(source="user.full_name", allow_null=True)
    pending_action = serializers.ChoiceField(
        choices=ResourceApiKeyActions.CHOICES,
        allow_blank=True,
        read_only=True,
    )
    limits = serializers.DictField(
        child=LimitValueField(),
        source="monthly_limits",
        allow_null=True,
        read_only=True,
        help_text="The month limits of spending_limits, per component type, for "
        "clients that know only monthly limits.",
    )
    spending_limits = SpendingLimitsField(
        allow_null=True,
        read_only=True,
        help_text="Limits per component type and period.",
    )
    spending_limit_status = serializers.SerializerMethodField()
    allowed_models = serializers.ListField(
        child=serializers.CharField(),
        allow_null=True,
        read_only=True,
        help_text="The key's own model list, as chosen.",
    )
    # What a command carries, so the agent's sweep replays the list a command
    # would have sent.
    effective_models = serializers.SerializerMethodField(
        help_text="The models the key can call: the resource's selection, then "
        "the key's list. The site agent applies this one."
    )
    current_usages = serializers.DictField(
        child=LimitValueField(), allow_null=True, read_only=True
    )
    usage_period = serializers.DateField(allow_null=True, read_only=True)
    estimated_cost = serializers.SerializerMethodField(
        help_text="What the key's usage this month costs at the unit prices of "
        "the resource's plan, without discounts or credits. Zero until the "
        "first usage report of the month; recomputed on every report."
    )
    paused_by_limit = serializers.BooleanField(
        allow_null=True,
        read_only=True,
        help_text=models.ResourceApiKey._meta.get_field("paused_by_limit").help_text,
    )
    limit_resumes_at = serializers.DateTimeField(
        allow_null=True,
        read_only=True,
        help_text=models.ResourceApiKey._meta.get_field("limit_resumes_at").help_text,
    )

    class Meta:
        model = models.ResourceApiKey
        fields = (
            "uuid",
            "resource_uuid",
            "resource_name",
            "resource_backend_id",
            "offering_uuid",
            "offering_name",
            "customer_uuid",
            "customer_name",
            "project_uuid",
            "project_name",
            "resource_plan_uuid",
            "resource_spending_limits",
            "client_id",
            "description",
            "state",
            "pending_action",
            "modified",
            "issued_at",
            "error_message",
            "user_uuid",
            "user_full_name",
            "limits",
            "spending_limits",
            "spending_limit_status",
            "allowed_models",
            "effective_models",
            "current_usages",
            "usage_period",
            "estimated_cost",
            "paused_by_limit",
            "limit_resumes_at",
        )

    @extend_schema_field(
        serializers.DecimalField(
            max_digits=common_mixins.PRICE_MAX_DIGITS,
            decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
            allow_null=True,
        )
    )
    def get_estimated_cost(self, api_key: models.ResourceApiKey):
        # The list annotates the figure for the current month; an instance
        # loaded otherwise (an action's response) works it out the same way.
        cost = getattr(api_key, "current_estimated_cost", None)
        if cost is None:
            cost = (
                api_key.estimated_cost
                if api_key.usage_period == models.ResourceApiKey.current_period()
                else Decimal(0)
            )
        return format_estimated_cost(cost)

    @extend_schema_field(SpendingLimitUsageSerializer(many=True, allow_null=True))
    def get_spending_limit_status(self, api_key: models.ResourceApiKey):
        """Each limit of the key with its usage so far, reset time and whether it is reached."""
        if not api_key.is_managed:
            return None
        return SpendingLimitUsageSerializer(
            api_key_spending_limits.get_status(api_key), many=True
        ).data

    @extend_schema_field(
        serializers.ListField(child=serializers.CharField(), allow_null=True)
    )
    def get_effective_models(self, instance) -> list[str] | None:
        return model_lists.effective_models(instance)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not instance.is_managed:
            for field in self.MANAGED_FIELDS:
                data[field] = None
        return data


class ResourceApiKeySettingsSerializer(serializers.Serializer):
    """The per-key settings shared by requesting and editing a key.

    Every setting is optional. An empty limit map is stored as null: the key then
    has no limit of its own. ``spending_limits`` sets the limits of every period;
    ``limits`` is the flat monthly shape key limits had before they had periods,
    and replaces only the month limits. A model list is stored as sent: ``["*"]``
    is every model and an empty list is none. The assignee is chosen only by a
    request. The description is a note, not a setting the agent applies.
    """

    description = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=models.ResourceApiKey._meta.get_field("description").max_length,
        help_text="A note telling the key apart from the resource's other keys, "
        "such as the environment that uses it. No command to the site agent "
        "carries it, so changing it alone issues none and needs no "
        "enable_api_key_provisioning. Everyone who can list the key reads it, "
        "the provider included.",
    )

    limits = serializers.DictField(
        child=LimitValueField(min_value=0),
        required=False,
        allow_null=True,
        help_text="Month limits per component type; zero or absent means no "
        "month limit. Replaces the month limits of spending_limits and keeps the "
        "other periods. Not together with spending_limits.",
    )
    spending_limits = SpendingLimitsField(
        required=False,
        allow_null=True,
        help_text="Limits per component type and period, replacing the key's "
        "limits; a null amount clears that period's limit. Only where the "
        "offering's api_key_limits is not off. A period other than month must "
        "be offered on the component and needs the offering's "
        "api_key_daily_usage. A limit may not exceed the resource's spending "
        "limit for the same period.",
    )
    allowed_models = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text='Models the key may call: ["*"] for every model, an empty list '
        "for none. Absent, a new key gets none and an edited one keeps its list.",
    )

    def get_resource(self, attrs) -> models.Resource:
        raise NotImplementedError

    def _validate_limits(self, attrs, resource, errors):
        """Turn ``limits`` or ``spending_limits`` into the key's new spending limits.

        The request's own value is kept beside them: the command checks it
        again with the key and the resource locked, as either may change
        meanwhile.
        """
        current = self.instance.spending_limits if self.instance else None
        if "limits" in attrs:
            field = "limits"
            if "spending_limits" in attrs:
                errors[field] = _("Set limits or spending_limits, not both.")
                return
            requested = (field, attrs.pop("limits"))
        elif "spending_limits" in attrs:
            field = "spending_limits"
            requested = (field, attrs["spending_limits"])
        else:
            return
        try:
            attrs["spending_limits"] = api_key_spending_limits.clean_requested_limits(
                requested, resource, current
            )
        except serializers.ValidationError as error:
            errors[field] = error.detail
        else:
            attrs[api_key_spending_limits.REQUESTED] = requested

    def get_kept_models(self) -> list[str]:
        """Models the key holds already, which it may keep."""
        return []

    def get_assignee_errors(self, resource, attrs) -> dict:
        """Errors in the assignee, keyed by field, gathered with the others."""
        return {}

    def validate(self, attrs):
        resource = self.get_resource(attrs)
        errors = self.get_assignee_errors(resource, attrs)
        self._validate_limits(attrs, resource, errors)
        if "allowed_models" in attrs:
            allowed_models = attrs["allowed_models"]
            all_models = models.ResourceApiKey.ALL_MODELS
            if len(set(allowed_models)) != len(allowed_models):
                errors["allowed_models"] = _("Models must not repeat.")
            elif all_models in allowed_models:
                # Every model the resource allows, so exempt from its selection,
                # and not a pattern that combines with names: it means every
                # model only on its own.
                if len(allowed_models) > 1:
                    errors["allowed_models"] = (
                        _("%s stands for every model and must be the only entry.")
                        % all_models
                    )
            else:
                # A key may only narrow what its resource allows.
                disallowed = model_lists.disallowed_models(
                    resource, allowed_models, self.get_kept_models()
                )
                if disallowed:
                    errors["allowed_models"] = _(
                        "The resource does not allow these models: %s."
                    ) % ", ".join(disallowed)
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class ResourceApiKeyCreateSerializer(ResourceApiKeySettingsSerializer):
    """Consumer request for a new key. Waldur mints nothing: the agent does."""

    resource = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.Resource.objects.all()
    )
    user = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=User.objects.all(),
        required=False,
        allow_null=True,
        help_text="Assignee. When set, only this user can reveal the key. It is "
        "held until the key is deleted.",
    )

    def get_resource(self, attrs):
        return attrs["resource"]

    def get_assignee_errors(self, resource, attrs):
        user = attrs.get("user")
        # A key is handed to someone working in the resource's project; an
        # organization role alone does not make someone a user of the resource.
        if user is not None and not resource.project.has_user(user):
            return {
                "user": _("The assignee must be a member of the resource's project.")
            }
        return {}


class ResourceApiKeyUpdateSerializer(ResourceApiKeySettingsSerializer):
    """Edit a key's limits, model allowlist or description."""

    def to_internal_value(self, data):
        # Refused rather than dropped: an assignee could once be edited, and a
        # dropped field would answer 200 to a change that never happened.
        if isinstance(data, Mapping) and "user" in data:
            raise serializers.ValidationError(
                {
                    "user": _(
                        "A key's assignee is set when the key is requested and "
                        "cannot be changed. Request a key for the new holder and "
                        "delete this one."
                    )
                }
            )
        return super().to_internal_value(data)

    def get_resource(self, attrs):
        return self.instance.resource

    def get_kept_models(self):
        return self.instance.allowed_models


class ResourceApiKeyUsageSerializer(serializers.Serializer):
    """Agent push: a key's usage per component type in one month, per day, or both."""

    usages = serializers.DictField(
        child=LimitValueField(min_value=0),
        required=False,
        help_text="The key's usage so far in billing_period, per component type. "
        "A figure never drops: one lower than the key holds for the month "
        "leaves the higher one. "
        "Rejected for a component that has daily amounts in that month.",
    )
    daily_usages = ComponentDailyUsageItemSerializer(
        many=True,
        required=False,
        max_length=MAX_DAILY_USAGE_ITEMS,
        help_text="The key's usage per UTC date and component type; a date "
        "reported again replaces its amount. The month's usage of a component "
        "with daily amounts is their sum. Needed for limits other than month and "
        "total. Days of a month before the one the key holds raise that month's "
        "figure for a total. "
        f"At most {MAX_DAILY_USAGE_ITEMS} items, dated from the start of the "
        "current year, or of the previous month when that is earlier.",
    )
    billing_period = serializers.DateField(
        required=False,
        help_text="Any day of the month usages belongs to; the current month "
        "when omitted. A later month than the key holds starts afresh. An "
        "earlier one, from the start of the current year or of the previous "
        "month when that is earlier, raises that month's figure for a total "
        "limit; older ones are refused.",
    )

    def validate_billing_period(self, value):
        period = core_utils.month_start(value).date()
        if period > models.ResourceApiKey.current_period():
            raise serializers.ValidationError(_("Usage cannot be reported ahead."))
        return period

    def _component_types(self):
        return set(
            self.context["api_key"].resource.offering.components.values_list(
                "type", flat=True
            )
        )

    def validate_usages(self, usages):
        unknown = sorted(set(usages) - self._component_types())
        if unknown:
            raise serializers.ValidationError(
                _("Unknown components: %s.") % ", ".join(unknown)
            )
        return usages

    def validate_daily_usages(self, daily_usages):
        unknown = sorted(
            {item["type"] for item in daily_usages} - self._component_types()
        )
        if unknown:
            raise serializers.ValidationError(
                _("Unknown components: %s.") % ", ".join(unknown)
            )
        today = spending_limits.utc_today()
        earliest = api_key_spending_limits.earliest_reportable_day(today)
        seen = set()
        for item in daily_usages:
            if item["date"] > today:
                raise serializers.ValidationError(
                    _("Usage cannot be reported ahead: %s.") % item["date"]
                )
            if item["date"] < earliest:
                raise serializers.ValidationError(
                    _(
                        "Usage before %(earliest)s counts for no limit and "
                        "cannot be reported: %(date)s."
                    )
                    % {"earliest": earliest, "date": item["date"]}
                )
            key = (item["type"], item["date"])
            if key in seen:
                raise serializers.ValidationError(
                    _("%(type)s is reported twice for %(date)s.")
                    % {"type": item["type"], "date": item["date"]}
                )
            seen.add(key)
        return daily_usages

    def validate(self, attrs):
        if "usages" not in attrs and not attrs.get("daily_usages"):
            raise serializers.ValidationError(_("Report usages, daily_usages or both."))
        return attrs


class ResourceApiKeyUsageTotalsSerializer(serializers.Serializer):
    usages = serializers.DictField(
        child=LimitValueField(),
        help_text="Usage per component type in the current month, summed over "
        "the keys, deleted ones included. Only comparable within one offering.",
    )
    estimated_cost = serializers.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
        help_text="The keys' estimated cost this month, summed. Unlike the "
        "usages it adds up across offerings.",
    )


class ResourceApiKeyInsightsQuerySerializer(serializers.Serializer):
    days = serializers.IntegerField(
        min_value=1,
        max_value=92,
        default=30,
        help_text="How many days, up to today, the per-day charts cover.",
    )


class ResourceApiKeyInsightsSerializer(serializers.Serializer):
    days = serializers.IntegerField()
    spent_this_month = serializers.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
    )
    daily_pace = serializers.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
        help_text="Average spend per day over the last 7 days.",
    )
    forecast_this_month = serializers.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
        help_text="This month's spend if the recent pace holds to its end.",
    )
    month_limit = serializers.DecimalField(
        max_digits=common_mixins.PRICE_MAX_DIGITS,
        decimal_places=common_mixins.PRICE_DECIMAL_PLACES,
        allow_null=True,
        help_text="The resource's own month limit as money; with resource_uuid only.",
    )
    runs_out = serializers.DateField(
        allow_null=True,
        help_text="When the month limit is reached at the recent pace, if this month.",
    )
    active_keys = serializers.IntegerField()
    paused_keys = serializers.IntegerField()
    charts = ChartSpecSerializer(many=True)


class ResourceApiKeySerializer(ResourceApiKeyStatusSerializer):
    """Reveal view — includes the decrypted key value."""

    api_key = serializers.SerializerMethodField()

    class Meta(ResourceApiKeyStatusSerializer.Meta):
        fields = ResourceApiKeyStatusSerializer.Meta.fields + ("api_key",)

    @extend_schema_field(serializers.CharField())
    def get_api_key(self, api_key: models.ResourceApiKey) -> str:
        return encryption.decrypt_value(api_key.key_ciphertext)


class ResourceApiKeyReportCreatedSerializer(serializers.Serializer):
    """Agent push: a freshly-applied key value (provision / add fulfilment)."""

    resource = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.Resource.objects.all()
    )
    client_id = serializers.CharField()
    api_key = serializers.CharField()


class ResourceApiKeySetKeySerializer(serializers.Serializer):
    """Agent push: a rotated key value for an existing key."""

    api_key = serializers.CharField()
    # Backends whose public identifier rotates together with the secret (an S3
    # access key) report the new one here. Backends with a stable client_id
    # (Envoy's "<backend_id>-<n>" slot) omit it and keep the one they were given.
    client_id = serializers.CharField(required=False, allow_blank=True)


class ResourceApiKeySetErredSerializer(serializers.Serializer):
    error_message = serializers.CharField()


class ResourceEndpointSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Name of the access endpoint")
    url = serializers.CharField(
        max_length=200,
        validators=[BackendURLValidator()],
        help_text="URL of the access endpoint",
    )


class ResourceEndpointsSerializer(serializers.Serializer):
    endpoints = ResourceEndpointSerializer(
        many=True, help_text="Access endpoints to set on the resource"
    )


class ResourceUpdateLimitsSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Order
        fields = ("limits", "request_comment", "attachment")

    limits = LimitsField(required=True)
    attachment = serializers.FileField(
        required=False,
        help_text=_("Optional PDF attachment for the limit update request."),
    )


class SetResourceSpendingLimitsSerializer(serializers.Serializer):
    """Body of ``set_spending_limits``.

    The component must not be named ``ResourceSpendingLimits``. The Python
    client names the inline ``spending_limits`` object on ``Resource`` that,
    and a clash makes it drop the ``Resource`` model.
    """

    spending_limits = SpendingLimitsField(
        help_text="The resource's spending limits, replacing the current ones: "
        "{component_type: {period: amount}}. A missing or null period clears "
        "that limit; an empty object clears them all.",
    )


# Who ResourceLimitChangeRequestCreateSerializer.validate_resource lets ask.
# Change the two together.
REQUESTS_LIMIT_CHANGE = access.custom(
    "A caller other than staff and support, for a resource their roles reach, "
    f"who holds {PermissionEnum.REQUEST_RESOURCE_LIMITS_CHANGE.value} on its "
    "project or organization. A personal access token needs that permission "
    "among its scopes and a binding that reaches the resource. Refused with "
    "400 to who may change the limits directly: who holds both "
    f"{PermissionEnum.UPDATE_RESOURCE_LIMITS.value} and "
    f"{PermissionEnum.CREATE_ORDER.value} on the resource's project or its "
    "organization."
)


class ResourceLimitChangeRequestCreateSerializer(serializers.ModelSerializer):
    resource = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Resource.objects.all(),
    )
    state = serializers.CharField(source="get_state_display", read_only=True)
    uuid = serializers.UUIDField(read_only=True)
    # The model field is a bare JSONField, so without this any JSON value at all
    # reached approve() and on into validate_limits. Typed like every other
    # limit payload; precision is settled per component in validate_limits.
    requested_limits = serializers.DictField(
        child=LimitValueField(min_value=0), required=True
    )

    class Meta:
        model = models.ResourceLimitChangeRequest
        fields = ("resource", "requested_limits", "uuid", "state")

    def validate_resource(self, resource):
        user = self.context["request"].user
        if user.is_staff or user.is_support:
            raise serializers.ValidationError(
                _(
                    "Staff and support users should use resource edit "
                    "instead of creating a request."
                )
            )
        # Checked first, so nothing below reveals anything about a resource the
        # user cannot see.
        accessible = filter_queryset_for_user(
            models.Resource.objects.filter(pk=resource.pk),
            user,
        )
        # A personal access token reaches only the resources its bindings do.
        accessible = PATScopeListFilter().filter_queryset(
            self.context["request"], accessible, self.context.get("view")
        )
        if not accessible.exists():
            raise serializers.ValidationError(
                _("You don't have access to this resource.")
            )
        if not utils.offering_allows_limit_change_requests(resource.offering):
            raise serializers.ValidationError(
                _("This offering does not accept limit change requests.")
            )
        # Changing limits directly also submits an order, so a user is only
        # redirected to that route when they can do both. Holding the limits
        # permission alone leaves the request flow as their way forward,
        # otherwise they would have no route at all.
        # The user's roles, not the request, deliberately: a True answer only
        # refuses the request, so a token's limits cannot be widened here, and
        # the direct route applies them on its own.
        can_update_directly = (
            has_permission(
                user, PermissionEnum.UPDATE_RESOURCE_LIMITS, resource.project
            )
            or has_permission(
                user, PermissionEnum.UPDATE_RESOURCE_LIMITS, resource.project.customer
            )
        ) and (
            has_permission(user, PermissionEnum.CREATE_ORDER, resource.project)
            or has_permission(
                user, PermissionEnum.CREATE_ORDER, resource.project.customer
            )
        )
        if can_update_directly:
            raise serializers.ValidationError(
                _(
                    "You have permission to change resource limits directly. "
                    "Use update limits instead of creating a request."
                )
            )
        # Asking is a permission of its own, so a role left without the direct
        # one -- an awarded project's, whose limits the call decides -- is not
        # handed a second way in. Checked on the request, so a token's scopes
        # and bindings apply.
        if not any(
            has_permission(
                self.context["request"],
                PermissionEnum.REQUEST_RESOURCE_LIMITS_CHANGE,
                scope,
            )
            for scope in (resource.project, resource.project.customer)
        ):
            raise PermissionDenied(
                _("You do not have permission to request a limit change.")
            )
        return resource

    def validate_requested_limits(self, value):
        if not value:
            raise serializers.ValidationError(_("Requested limits must not be empty."))
        return value

    def validate(self, attrs):
        resource = attrs.get("resource")
        user = self.context["request"].user
        if (
            resource
            and models.ResourceLimitChangeRequest.objects.filter(
                resource=resource,
                created_by=user,
                state=ReviewStates.PENDING,
            ).exists()
        ):
            raise serializers.ValidationError(
                _("You already have a pending limit change request for this resource.")
            )
        if (
            resource
            and "requested_limits" in attrs
            and not permissions.may_lower_increase_only_limits(
                self.context["request"], resource
            )
        ):
            # Checked again on approval, against the limits held by then.
            utils.validate_requested_limit_increase_only(
                resource, attrs["requested_limits"]
            )
        return attrs

    def create(self, validated_data):
        request = self.context["request"]
        validated_data["created_by"] = request.user
        validated_data["state"] = ReviewStates.PENDING
        return super().create(validated_data)


# Who ResourceEndDateChangeRequestCreateSerializer.validate_resource lets ask.
# Change the two together.
REQUESTS_END_DATE_CHANGE = access.custom(
    "A caller other than staff and support, for a resource their roles reach, "
    f"who holds {PermissionEnum.REQUEST_RESOURCE_END_DATE_CHANGE.value} on its "
    "project or organization. A personal access token needs that permission "
    "among its scopes and a binding that reaches the resource. Refused with "
    "400 to who may set the end date directly: who holds "
    f"{PermissionEnum.SET_RESOURCE_END_DATE.value} on the resource's project or "
    "its organization."
)


class ResourceEndDateChangeRequestCreateSerializer(serializers.ModelSerializer):
    resource = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Resource.objects.all(),
    )
    state = serializers.CharField(source="get_state_display", read_only=True)
    uuid = serializers.UUIDField(read_only=True)

    class Meta:
        model = models.ResourceEndDateChangeRequest
        fields = ("resource", "requested_end_date", "comment", "uuid", "state")

    def validate_resource(self, resource):
        user = self.context["request"].user
        if user.is_staff or user.is_support:
            raise serializers.ValidationError(
                _(
                    "Staff and support users should use resource edit "
                    "instead of creating a request."
                )
            )
        # Checked first, so nothing below reveals anything about a resource the
        # user cannot see.
        accessible = filter_queryset_for_user(
            models.Resource.objects.filter(pk=resource.pk),
            user,
        )
        # A personal access token reaches only the resources its bindings do.
        accessible = PATScopeListFilter().filter_queryset(
            self.context["request"], accessible, self.context.get("view")
        )
        if not accessible.exists():
            raise serializers.ValidationError(
                _("You don't have access to this resource.")
            )
        if not utils.offering_allows_end_date_change_requests(resource.offering):
            raise serializers.ValidationError(
                _("This offering does not accept end date change requests.")
            )
        # Mirrors permissions.user_can_set_end_date_as_consumer: this permission
        # writes the date directly, so a request would be an approval the user
        # could grant themselves. Everyone else asks. The user's roles, not the
        # request, deliberately: a True answer only refuses the request, so a
        # token's limits cannot be widened here.
        if any(
            has_permission(user, PermissionEnum.SET_RESOURCE_END_DATE, scope)
            for scope in (resource.project, resource.project.customer)
        ):
            raise serializers.ValidationError(
                _(
                    "You have permission to change the resource end date directly. "
                    "Use set end date instead of creating a request."
                )
            )
        # Asking is a permission of its own, as for limit change requests.
        # Checked on the request, so a token's scopes and bindings apply.
        if not any(
            has_permission(
                self.context["request"],
                PermissionEnum.REQUEST_RESOURCE_END_DATE_CHANGE,
                scope,
            )
            for scope in (resource.project, resource.project.customer)
        ):
            raise PermissionDenied(
                _("You do not have permission to request an end date change.")
            )
        return resource

    def validate(self, attrs):
        resource = attrs.get("resource")
        requested_end_date = attrs.get("requested_end_date")
        user = self.context["request"].user

        if resource and requested_end_date:
            if resource.end_date == requested_end_date:
                raise serializers.ValidationError(
                    _("Requested end date is identical to the current end date.")
                )
            utils.validate_end_date_for_resource(resource, requested_end_date)

        if (
            resource
            and models.ResourceEndDateChangeRequest.objects.filter(
                resource=resource,
                created_by=user,
                state=ReviewStates.PENDING,
            ).exists()
        ):
            raise serializers.ValidationError(
                _(
                    "You already have a pending end date change request "
                    "for this resource."
                )
            )
        return attrs

    def create(self, validated_data):
        request = self.context["request"]
        validated_data["created_by"] = request.user
        validated_data["state"] = ReviewStates.PENDING
        return super().create(validated_data)


class ResourceEndDateChangeRequestSerializer(serializers.HyperlinkedModelSerializer):
    @staticmethod
    def eager_load(queryset, request=None):
        return queryset.select_related(
            "resource__project__customer",
            "resource__offering",
            "created_by",
            "reviewed_by",
        )

    state = serializers.CharField(source="get_state_display", read_only=True)
    resource_uuid = serializers.UUIDField(read_only=True, source="resource.uuid")
    resource_name = serializers.CharField(read_only=True, source="resource.name")
    project_uuid = serializers.UUIDField(read_only=True, source="resource.project.uuid")
    project_name = serializers.CharField(read_only=True, source="resource.project.name")
    customer_uuid = serializers.UUIDField(
        read_only=True, source="resource.project.customer.uuid"
    )
    customer_name = serializers.CharField(
        read_only=True, source="resource.project.customer.name"
    )
    offering_uuid = serializers.UUIDField(
        read_only=True, source="resource.offering.uuid"
    )
    offering_name = serializers.CharField(
        read_only=True, source="resource.offering.name"
    )
    created_by_full_name = serializers.CharField(
        read_only=True, source="created_by.full_name", allow_null=True
    )
    created_by_uuid = serializers.UUIDField(
        read_only=True, source="created_by.uuid", allow_null=True
    )
    reviewed_by_full_name = serializers.CharField(
        read_only=True, source="reviewed_by.full_name", allow_null=True
    )
    reviewed_by_uuid = serializers.UUIDField(
        read_only=True, source="reviewed_by.uuid", allow_null=True
    )
    current_end_date = serializers.DateField(
        read_only=True, source="resource.end_date", allow_null=True
    )

    class Meta:
        model = models.ResourceEndDateChangeRequest
        fields = (
            "url",
            "uuid",
            "state",
            "resource",
            "resource_uuid",
            "resource_name",
            "project_uuid",
            "project_name",
            "customer_uuid",
            "customer_name",
            "offering_uuid",
            "offering_name",
            "requested_end_date",
            "current_end_date",
            "comment",
            "created",
            "created_by_uuid",
            "created_by_full_name",
            "reviewed_at",
            "reviewed_by_uuid",
            "reviewed_by_full_name",
            "review_comment",
            "backend_id",
        )
        read_only_fields = ("backend_id",)
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-end-date-change-request-detail",
            },
            "resource": {
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-detail",
            },
        }


class ResourceEndDateChangeRequestBackendIDSerializer(serializers.ModelSerializer):
    """Lets an external approval system record its own identifier on a request."""

    class Meta:
        model = models.ResourceEndDateChangeRequest
        fields = ("backend_id",)


class ResourceLimitChangeRequestSerializer(serializers.HyperlinkedModelSerializer):
    @staticmethod
    def eager_load(queryset, request=None):
        return queryset.select_related(
            "resource__project__customer",
            "resource__offering",
            "created_by",
            "reviewed_by",
        )

    state = serializers.CharField(source="get_state_display", read_only=True)
    resource_uuid = serializers.UUIDField(read_only=True, source="resource.uuid")
    resource_name = serializers.CharField(read_only=True, source="resource.name")
    project_uuid = serializers.UUIDField(read_only=True, source="resource.project.uuid")
    project_name = serializers.CharField(read_only=True, source="resource.project.name")
    customer_uuid = serializers.UUIDField(
        read_only=True, source="resource.project.customer.uuid"
    )
    customer_name = serializers.CharField(
        read_only=True, source="resource.project.customer.name"
    )
    offering_uuid = serializers.UUIDField(
        read_only=True, source="resource.offering.uuid"
    )
    offering_name = serializers.CharField(
        read_only=True, source="resource.offering.name"
    )
    created_by_full_name = serializers.CharField(
        read_only=True, source="created_by.full_name", allow_null=True
    )
    created_by_uuid = serializers.UUIDField(
        read_only=True, source="created_by.uuid", allow_null=True
    )
    reviewed_by_full_name = serializers.CharField(
        read_only=True, source="reviewed_by.full_name", allow_null=True
    )
    reviewed_by_uuid = serializers.UUIDField(
        read_only=True, source="reviewed_by.uuid", allow_null=True
    )
    current_limits = serializers.DictField(read_only=True, source="resource.limits")

    class Meta:
        model = models.ResourceLimitChangeRequest
        fields = (
            "url",
            "uuid",
            "state",
            "resource",
            "resource_uuid",
            "resource_name",
            "project_uuid",
            "project_name",
            "customer_uuid",
            "customer_name",
            "offering_uuid",
            "offering_name",
            "requested_limits",
            "current_limits",
            "created",
            "created_by_uuid",
            "created_by_full_name",
            "reviewed_at",
            "reviewed_by_uuid",
            "reviewed_by_full_name",
            "review_comment",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-limit-change-request-detail",
            },
            "resource": {
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-detail",
            },
        }


class ResourceReallocateTargetSerializer(serializers.Serializer):
    resource_uuid = serializers.UUIDField(required=True)
    allocated_limits = serializers.DictField(
        child=LimitValueField(min_value=0),
        required=True,
    )


class ResourceReallocateLimitsSerializer(serializers.Serializer):
    limits = serializers.DictField(
        child=LimitValueField(min_value=0),
        required=True,
    )

    targets = ResourceReallocateTargetSerializer(many=True, required=True)


class ResourceBackendIDSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Resource
        fields = ("backend_id",)


class ResourceEffectiveIDSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Resource
        fields = ("effective_id",)


class OrderBackendIDSerializer(serializers.ModelSerializer):
    backend_id = serializers.CharField(write_only=True, required=True, max_length=255)

    class Meta:
        model = models.Order
        fields = ("backend_id",)


class OfferingBackendIdRulesUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Offering
        fields = ("backend_id_rules",)

    def validate_backend_id_rules(self, value):
        utils.validate_backend_id_rules(value)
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


class ResourceSlugSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Resource
        fields = ("slug",)

    def validate_slug(self, value):
        core_serializers.validate_unique_slug(models.Resource, value, self.instance)
        return value


class ResourceDownscaledSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Resource
        fields = ("downscaled",)


class ResourcePausedSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Resource
        fields = ("paused",)


class ResourceRestrictMemberAccessSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Resource
        fields = ("restrict_member_access",)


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


class ResourceVersionUserSerializer(serializers.Serializer):
    """Serializer for user information in resource version history."""

    uuid = serializers.UUIDField()
    username = serializers.CharField()
    full_name = serializers.CharField()


class ResourceVersionSerializer(serializers.Serializer):
    """Serializer for reversion Version objects for Resource history."""

    id = serializers.IntegerField()
    revision_date = serializers.DateTimeField(source="revision.date_created")
    revision_user = serializers.SerializerMethodField()
    revision_comment = serializers.CharField(
        source="revision.comment", allow_blank=True
    )
    serialized_data = serializers.SerializerMethodField()

    def get_revision_user(self, obj) -> dict | None:
        user = obj.revision.user
        if user:
            return {
                "uuid": user.uuid,
                "username": user.username,
                "full_name": user.full_name,
            }
        return None

    def get_serialized_data(self, obj) -> dict:
        import json

        return json.loads(obj.serialized_data)[0]["fields"]


class ResourceOptionsSerializer(serializers.ModelSerializer):
    # Pre-shared keys sent with the option values, by option name; set when the
    # options are validated.
    option_secrets = None

    class Meta:
        model = models.Resource
        fields = ("options",)

    @property
    def is_provider_update(self):
        """The provider's direct update, which may change an IPsec provider end."""
        view = self.context.get("view")
        return getattr(view, "action", None) == "update_options_direct"

    def validate_options(self, attrs):
        resource: models.Resource = self.instance
        resource_options = resource.offering.resource_options
        if not resource_options or not resource_options.get("options"):
            raise serializers.ValidationError(
                "Metadata for resource options is not defined."
            )

        if (
            models.Order.objects.filter(
                resource=resource,
                state__in=(
                    OrderStates.PENDING_CONSUMER,
                    OrderStates.PENDING_PROVIDER,
                    OrderStates.EXECUTING,
                ),
            )
            .filter(
                Q(attributes__new_options__isnull=False)
                | Q(attributes__old_options__isnull=False)
            )
            .exists()
        ):
            raise IncorrectStateException(
                _("There's a pending order for changing resource options.")
            )

        options = resource_options["options"]
        hidden = get_hidden_options(options, {**(self.instance.options or {}), **attrs})
        submitted = attrs
        # Store the values as validate_options returns them, transformed, and
        # check those for uniqueness, as they are what other resources hold.
        attrs = validate_options(
            model_lists.selection_options(resource.offering, options),
            attrs,
            optional=True,
            hidden=hidden,
            # An IPsec option keeps its provider end, and is checked against
            # the networks of the order options the resource was created with.
            stored={**(resource.attributes or {}), **(resource.options or {})},
            trust_provider_end=self.is_provider_update,
        )
        # A customer may send a new secret with the values; the view
        # stores it encrypted once the change is accepted.
        self.option_secrets = get_submitted_secrets(options, submitted, hidden)
        model_lists.validate_selection(resource.offering, attrs)
        self._validate_unique_options(attrs)
        return strip_hidden_options(
            options, {**(self.instance.options or {}), **attrs}, hidden
        )

    def _validate_unique_options(self, values):
        # Only values that change are checked, as at provider approval: a
        # client may send the whole option set, and a value the resource
        # already holds, even one it shares with another resource from before
        # the option was made unique, must not block the change.
        resource: models.Resource = self.instance
        current = resource.options or {}
        utils.validate_unique_options(
            resource.offering,
            resource.offering.resource_options.get("options"),
            {key: value for key, value in values.items() if current.get(key) != value},
            "options",
            exclude_resource=resource,
        )

    def lock_and_validate_unique_options(self):
        """Re-check the submitted values under the offering lock.

        Must run inside the transaction that writes them: the resource update
        below, or the update order that carries them when the offering changes
        options through orders.
        """
        resource: models.Resource = self.instance
        utils.lock_offering_for_unique_options(
            resource.offering, resource.offering.resource_options.get("options")
        )
        submitted = self.initial_data.get("options")
        if isinstance(submitted, dict):
            self._validate_unique_options(
                {
                    key: value
                    for key, value in self.validated_data.get("options", {}).items()
                    if key in submitted
                }
            )

    def update(self, instance, validated_data):
        with transaction.atomic():
            self.lock_and_validate_unique_options()
            # Saved over the row as it is under the lock: a change to the model
            # selection is told to the resource's keys by comparing it with the
            # stored one, which a concurrent update may have changed since the
            # instance was read.
            locked = models.Resource.objects.select_for_update().get(pk=instance.pk)
            return super().update(locked, validated_data)


class ResourceOfferingSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Offering
        fields = ("name", "uuid")


class BaseComponentSerializer(
    core_serializers.RestrictedSerializerMixin, serializers.Serializer
):
    type = serializers.ReadOnlyField(source="component.type")
    name = serializers.ReadOnlyField(source="component.name")
    measured_unit = serializers.ReadOnlyField(source="component.measured_unit")


class CategoryComponentUsageSerializer(
    BaseComponentSerializer,
    serializers.ModelSerializer,
):
    category_title = serializers.ReadOnlyField(source="component.category.title")
    category_uuid = serializers.UUIDField(
        read_only=True, source="component.category.uuid"
    )
    scope = core_serializers.GenericRelatedField(
        related_models=(structure_models.Project, structure_models.Customer)
    )

    class Meta:
        model = models.CategoryComponentUsage
        fields = (
            "name",
            "type",
            "measured_unit",
            "category_title",
            "category_uuid",
            "date",
            "reported_usage",
            "fixed_usage",
            "scope",
        )


class BaseComponentUsageSerializer(
    BaseComponentSerializer, serializers.ModelSerializer
):
    # Deprecated alias for missing_usage_policy == REUSE, kept so that existing
    # API consumers (including older remote Waldur deployments) keep working.
    recurring = serializers.SerializerMethodField(
        help_text="Deprecated, use missing_usage_policy instead. "
        "True when the reported value is reused every month until changed."
    )

    class Meta:
        model = models.ComponentUsage
        fields = (
            "uuid",
            "created",
            "description",
            "type",
            "name",
            "measured_unit",
            "usage",
            "date",
            "missing_usage_policy",
            "recurring",
        )

    def get_recurring(self, instance) -> bool:
        return instance.missing_usage_policy == MissingUsagePolicies.REUSE


class ComponentUsageSerializer(BaseComponentUsageSerializer):
    resource_name = serializers.ReadOnlyField(source="resource.name")
    resource_uuid = serializers.UUIDField(read_only=True, source="resource.uuid")

    offering_name = serializers.ReadOnlyField(source="resource.offering.name")
    offering_uuid = serializers.UUIDField(
        read_only=True, source="resource.offering.uuid"
    )

    project_uuid = serializers.SerializerMethodField()
    project_name = serializers.SerializerMethodField()

    customer_name = serializers.SerializerMethodField()
    customer_uuid = serializers.SerializerMethodField()

    # TODO: temporary functionality, remove after full migration to the new SLURM plugin
    usage = serializers.SerializerMethodField()

    class Meta(BaseComponentUsageSerializer.Meta):
        fields = BaseComponentUsageSerializer.Meta.fields + (
            "resource_name",
            "resource_uuid",
            "offering_name",
            "offering_uuid",
            "project_name",
            "project_uuid",
            "customer_name",
            "customer_uuid",
            "billing_period",
            "modified_by",
        )

    def get_project_uuid(self, instance) -> str:
        return instance.resource.project.uuid

    def get_project_name(self, instance) -> str:
        return instance.resource.project.name

    def get_customer_uuid(self, instance) -> str:
        return instance.resource.project.customer.uuid

    def get_customer_name(self, instance) -> str:
        return instance.resource.project.customer.name

    def get_usage(self, instance) -> int:
        # TODO: temporary functionality, remove after full migration to the new SLURM plugin
        from waldur_mastermind.marketplace.enums import (
            SLURM_OFFERING as SLURM_PLUGIN_NAME,
        )

        if (
            instance.plan_period is None
            or instance.plan_period.plan.offering.type != SLURM_PLUGIN_NAME
        ):
            return instance.usage

        converted_usage = convert_slurm_usage(instance.usage, instance.component.type)
        return converted_usage

    def get_fields(self):
        fields = super().get_fields()

        query_fields = self.context["request"].query_params.getlist("field")

        if self.instance and query_fields:
            selected_field = {}

            for f in fields.keys():
                if f in query_fields:
                    selected_field[f] = fields[f]

            return selected_field

        return fields


class ComponentUserUsageSerializer(
    core_serializers.RestrictedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    user = serializers.HyperlinkedRelatedField(
        queryset=models.OfferingUser.objects.all(),
        view_name="marketplace-offering-user-detail",
        lookup_field="uuid",
    )
    component_usage = serializers.HyperlinkedRelatedField(
        queryset=models.ComponentUsage.objects.all(),
        view_name="marketplace-component-usage-detail",
        lookup_field="uuid",
    )
    measured_unit = serializers.ReadOnlyField(
        source="component_usage.component.measured_unit"
    )
    component_type = serializers.ReadOnlyField(source="component_usage.component.type")
    date = serializers.ReadOnlyField(source="component_usage.date")
    billing_period = serializers.ReadOnlyField(source="component_usage.billing_period")

    resource_name = serializers.ReadOnlyField(source="component_usage.resource.name")
    resource_uuid = serializers.UUIDField(
        read_only=True, source="component_usage.resource.uuid"
    )

    offering_name = serializers.ReadOnlyField(
        source="component_usage.resource.offering.name"
    )
    offering_uuid = serializers.UUIDField(
        read_only=True, source="component_usage.resource.offering.uuid"
    )

    project_uuid = serializers.UUIDField(
        read_only=True, source="component_usage.resource.project.uuid"
    )
    project_name = serializers.ReadOnlyField(
        source="component_usage.resource.project.name"
    )

    customer_name = serializers.ReadOnlyField(
        source="component_usage.resource.project.customer.name"
    )
    customer_uuid = serializers.UUIDField(
        read_only=True, source="component_usage.resource.project.customer.uuid"
    )
    # TODO: temporary functionality, remove after full migration to the new SLURM plugin
    usage = serializers.SerializerMethodField()

    class Meta:
        fields = (
            "uuid",
            "user",
            "username",
            "component_usage",
            "usage",
            "measured_unit",
            "description",
            "created",
            "modified",
            "backend_id",
            "resource_name",
            "resource_uuid",
            "offering_name",
            "offering_uuid",
            "project_name",
            "project_uuid",
            "customer_name",
            "customer_uuid",
            "component_type",
            "date",
            "billing_period",
        )
        model = models.ComponentUserUsage

    def get_usage(self, instance) -> int:
        # TODO: temporary functionality, remove after full migration to the new SLURM plugin
        from waldur_mastermind.marketplace.enums import (
            SLURM_OFFERING as SLURM_PLUGIN_NAME,
        )

        # The first check ensures that the second one doesn't fail is the plan period is None
        if (
            instance.component_usage.plan_period is None
            or instance.component_usage.plan_period.plan.offering.type
            != SLURM_PLUGIN_NAME
        ):
            return instance.usage

        converted_usage = convert_slurm_usage(
            instance.usage, instance.component_usage.component.type
        )
        return converted_usage


# Billing types whose ComponentUsage records never feed usage-based invoicing
# (only USAGE components are billed from usage). Reporting them is display-only
# — it updates resource.current_usages and the usage history shown in Homeport —
# so it is safe to accept, including when backfilling a past billing period.
DISPLAY_ONLY_BILLING_TYPES = (BillingTypes.LIMIT, BillingTypes.ONE_TIME)

# Who counts as the service provider when a usage report carries a date: an
# offering manager holds the permission on the offering, the owner on its
# organization, a service provider manager on its ServiceProvider record. The
# same people may report usage at all (USAGE_REPORTER_SOURCES in views.py); a
# site agent's user is often an offering manager and always dates its reports.
PROVIDER_USAGE_SOURCES = ["*", "customer", "customer.serviceprovider"]

PAST_PERIOD_BACKFILL_ERROR = _(
    "Service providers can only specify date for limit-based or prepaid billing components when backfilling past billing periods."
)


def has_mutable_invoice_for_period(resource, date_value):
    """Whether the resource's customer already has an invoice for the billing
    period of ``date_value`` that still accepts modifications.

    Mirrors the gate applied when usage is actually written into an invoice
    item, see billing_usage.BillingUsageProcessor._create_or_update_usage_invoice_item.
    """
    if not date_value:
        return False

    billing_period = core_utils.month_start(date_value)
    invoice = Invoice.objects.filter(
        customer=resource.project.customer,
        year=billing_period.year,
        month=billing_period.month,
    ).first()
    return bool(invoice) and invoice.state in Invoice.States.MUTABLE_STATES


def provider_may_report_past_period(resource, component, plan, date_value):
    """Whether a service provider may report a component's usage for the past
    billing period of ``date_value``.

    Limit-based and prepaid usage is display-only, so it may always be
    backfilled. Usage-based usage creates invoice items, so it may be
    backfilled only while the customer's invoice for that period can still
    change (the finalization grace period). Totals and per-user usage follow
    this one rule.
    """
    billing_type = billing_mode.resolve_component(component, plan).billing_type
    if billing_type in DISPLAY_ONLY_BILLING_TYPES:
        return True
    return billing_type == BillingTypes.USAGE and has_mutable_invoice_for_period(
        resource, date_value
    )


class ComponentUserUsageCreateSerializer(serializers.ModelSerializer):
    user = serializers.HyperlinkedRelatedField(
        queryset=models.OfferingUser.objects.all(),
        view_name="marketplace-offering-user-detail",
        lookup_field="uuid",
        required=False,
    )
    date = serializers.DateTimeField(
        required=False,
        help_text="Date for usage reporting (staff and service providers for limit-based components). If not provided, current date is used.",
    )

    def validate_date(self, value):
        if not value:
            return value

        if has_staff_access(self.context["request"]):
            return value

        # Get the component usage to check if user is service provider
        component_usage = self.context["view"].get_object()
        resource = component_usage.resource

        # Only a service provider may date a report; which periods it may
        # reach is checked in validate, for dated and undated reports alike.
        if has_permission_on_any_source(
            self.context["request"],
            PermissionEnum.SET_RESOURCE_USAGE,
            resource.offering,
            PROVIDER_USAGE_SOURCES,
            binding_on_path=True,
        ):
            return value

        raise serializers.ValidationError(
            _(
                "Only staff users and service providers can specify date for backfilling."
            )
        )

    def _validate_billing_period(self, component_usage, date_value):
        """Apply set_usage's past-period rule to the period actually written.

        A dated item goes to the date's billing period; an undated one to the
        component usage the URL names, which may itself be in a past period.
        """
        # The same local month the view writes a dated item to.
        billing_period = core_utils.month_start(
            timezone.localtime(date_value)
            if date_value
            else component_usage.billing_period
        )
        if billing_period >= core_utils.month_start(timezone.now()):
            return
        if has_staff_access(self.context["request"]):
            return
        resource = component_usage.resource
        plan = (
            component_usage.plan_period.plan
            if component_usage.plan_period
            else resource.plan
        )
        if not provider_may_report_past_period(
            resource, component_usage.component, plan, billing_period
        ):
            raise serializers.ValidationError({"date": PAST_PERIOD_BACKFILL_ERROR})

    def validate(self, attrs):
        user = attrs.get("user")
        component_usage = self.context["view"].get_object()
        new_usage = attrs.get("usage", 0)
        self._validate_billing_period(component_usage, attrs.get("date"))

        usage_limit = models.ComponentUserUsageLimit.objects.filter(
            resource=component_usage.resource,
            component=component_usage.component,
            user=user,
        ).first()

        if usage_limit:
            total_usage = (
                models.ComponentUserUsage.objects.filter(
                    user=user, component_usage=component_usage
                ).aggregate(total=Sum("usage"))["total"]
                or 0
            )

            if total_usage + new_usage > usage_limit.limit:
                raise serializers.ValidationError(
                    f"Usage limit exceeded. Maximum allowed: {usage_limit.limit}, "
                    f"current usage: {total_usage}, additional: {new_usage}."
                )

        return attrs

    class Meta:
        model = models.ComponentUserUsage
        fields = (
            "usage",
            "username",
            "user",
            "date",
        )


class ComponentUserUsageBulkCreateSerializer(serializers.Serializer):
    usages = ComponentUserUsageCreateSerializer(many=True)

    def validate_usages(self, value):
        if not value:
            raise serializers.ValidationError(_("At least one usage item is required."))
        return value


class ComponentUsageMonthlySerializer(
    core_serializers.RestrictedSerializerMixin, serializers.ModelSerializer
):
    offering_uuid = serializers.UUIDField(
        source="component.offering.uuid", read_only=True
    )
    offering_name = serializers.CharField(
        source="component.offering.name", read_only=True
    )
    offering_type = serializers.CharField(
        source="component.offering.type", read_only=True
    )
    service_provider_uuid = serializers.UUIDField(
        source="component.offering.customer.uuid", read_only=True
    )
    service_provider_name = serializers.CharField(
        source="component.offering.customer.name", read_only=True
    )
    category_uuid = serializers.UUIDField(
        source="component.offering.category.uuid", read_only=True
    )
    category_title = serializers.CharField(
        source="component.offering.category.title", read_only=True
    )
    component_type = serializers.CharField(source="component.type", read_only=True)
    component_name = serializers.CharField(source="component.name", read_only=True)
    measured_unit = serializers.CharField(
        source="component.measured_unit", read_only=True
    )
    billing_type = serializers.CharField(
        source="component.billing_type", read_only=True
    )
    limit_period = serializers.CharField(
        source="component.limit_period", read_only=True
    )
    limit_amount = serializers.IntegerField(
        source="component.limit_amount", read_only=True
    )
    billing_period = serializers.DateField()

    class Meta:
        model = models.ComponentUsageMonthly
        fields = (
            "offering_uuid",
            "offering_name",
            "offering_type",
            "service_provider_uuid",
            "service_provider_name",
            "category_uuid",
            "category_title",
            "component_type",
            "component_name",
            "measured_unit",
            "billing_type",
            "limit_amount",
            "limit_period",
            "billing_period",
            "total_consumed",
            "total_allocated",
            "usage_percent",
        )


class ResourcePlanPeriodSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.ResourcePlanPeriod
        fields = ("uuid", "plan_name", "plan_uuid", "start", "end", "components")

    plan_name = serializers.ReadOnlyField(source="plan.name")
    plan_uuid = serializers.UUIDField(read_only=True, source="plan.uuid")
    components = BaseComponentUsageSerializer(source="current_components", many=True)


class ImportResourceSerializer(serializers.Serializer):
    backend_id = serializers.CharField(help_text="Backend identifier of the resource")
    project = serializers.SlugRelatedField(
        queryset=structure_models.Project.available_objects.all(),
        slug_field="uuid",
        help_text="Target project for the resource",
    )
    plan = serializers.SlugRelatedField(
        queryset=models.Plan.objects.all(), slug_field="uuid", required=False
    )
    # The field contains optional data required for importing resources in different plugins
    # For example, tenant_uuid is expected for successful linking cluster to an OpenStack tenant
    # A callable default stays out of the schema: the Python client cannot read
    # `default: {}` on a nullable object and drops ImportResourceRequest.
    additional_details = serializers.JSONField(
        required=False,
        allow_null=True,
        default=dict,
        write_only=True,
    )

    def validate_additional_details(self, value):
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError(_("A JSON object is expected."))
        return value

    def get_fields(self):
        fields = super().get_fields()

        request = self.context["request"]
        user = request.user
        fields["project"].queryset = filter_queryset_for_user(
            fields["project"].queryset, user
        )
        return fields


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


class ComponentUsageItemSerializer(serializers.Serializer):
    type = serializers.CharField(help_text="Type of the component")
    amount = serializers.DecimalField(
        decimal_places=2, max_digits=20, help_text="Usage amount"
    )
    description = serializers.CharField(
        required=False, allow_blank=True, help_text="Optional description of usage"
    )
    missing_usage_policy = serializers.ChoiceField(
        choices=MissingUsagePolicies.CHOICES,
        required=False,
        help_text="What to record for this component when the following billing "
        "period passes with no usage report.",
    )
    recurring = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Deprecated, use missing_usage_policy instead. "
        "True is equivalent to missing_usage_policy='reuse'.",
    )

    def validate(self, attrs):
        policy = attrs.get("missing_usage_policy")
        recurring = attrs.pop("recurring", None)

        if policy is None:
            attrs["missing_usage_policy"] = (
                MissingUsagePolicies.REUSE if recurring else MissingUsagePolicies.NONE
            )
        elif recurring is not None and recurring != (
            policy == MissingUsagePolicies.REUSE
        ):
            raise rf_exceptions.ValidationError(
                {
                    "recurring": _(
                        "Conflicting values of recurring and missing_usage_policy. "
                        "Use missing_usage_policy alone."
                    )
                }
            )

        return attrs


class ComponentUsageCreateSerializer(serializers.Serializer):
    usages = ComponentUsageItemSerializer(
        many=True,
        help_text="List of component usage items to report, each the total of "
        "the billing month so far. May be empty when daily_usages is given.",
    )
    daily_usages = ComponentDailyUsageItemSerializer(
        many=True,
        required=False,
        max_length=MAX_DAILY_USAGE_ITEMS,
        help_text="Usage of usage-based components per UTC date. The month's "
        "usage is then the sum of its days, and a month total for a month that "
        "has daily amounts is rejected. Needed for day and week spending limits. "
        f"At most {MAX_DAILY_USAGE_ITEMS} items.",
    )
    plan_period = serializers.SlugRelatedField(
        queryset=models.ResourcePlanPeriod.objects.all(),
        slug_field="uuid",
        required=False,
        help_text="UUID of the specific resource plan period for usage reporting",
    )
    resource = serializers.SlugRelatedField(
        queryset=models.Resource.objects.all(),
        slug_field="uuid",
        required=False,
        help_text="UUID of the resource for usage reporting (required if plan_period not provided)",
    )
    date = serializers.DateTimeField(
        required=False,
        help_text="Date for usage reporting (staff and service providers for limit-based components). If not provided, current date is used.",
    )

    def _is_backfillable_component_usage(self, attrs):
        """Check that every reported component is safe to backfill.

        Backfilling a past period is only forbidden for USAGE components,
        because those directly create retroactive invoice items. Limit-based
        and prepaid (one-time) usage is display-only, so it is safe to backfill.

        USAGE components are allowed too when the resource's customer already
        has a mutable (not yet frozen) invoice for the backfilled billing
        period.
        """
        plan_period = attrs.get("plan_period")
        resource = plan_period and plan_period.resource or attrs.get("resource")
        if not resource:
            return False

        components_map = self.get_components_map(resource.plan.offering)
        return all(
            provider_may_report_past_period(
                resource, component, resource.plan, attrs.get("date")
            )
            for component in (
                components_map.get(usage.get("type"))
                for usage in attrs.get("usages", [])
            )
            if component
        )

    def validate_date(self, value):
        if not value:
            return value

        if has_staff_access(self.context["request"]):
            return value

        # Defer validation for service providers until we have access to the resource
        # in the main validate method
        return value

    def validate_plan_period(self, plan_period):
        date = datetime.date.today()
        if plan_period.end and plan_period.end < core_utils.month_start(date):
            raise serializers.ValidationError(_("Billing period is closed."))
        return plan_period

    @classmethod
    def get_components_map(cls, offering) -> dict[str, models.OfferingComponent]:
        # Allow reporting usage for usage-based, limit-based and prepaid
        # (one-time) components. Only USAGE components feed usage-based
        # invoicing; limit and prepaid usage is display-only (updates
        # resource.current_usages and the usage history shown in Homeport),
        # so accepting it does not affect billing.
        components = offering.components.filter(
            billing_type__in=[
                BillingTypes.USAGE,
                BillingTypes.LIMIT,
                BillingTypes.ONE_TIME,
            ]
        )
        return {component.type: component for component in components}

    def validate(self, attrs):
        attrs = super().validate(attrs)
        plan_period = attrs.get("plan_period")
        resource = plan_period and plan_period.resource or attrs.get("resource")
        if not resource:
            raise rf_exceptions.ValidationError(
                _("Either plan_period or resource should be provided.")
            )

        if not resource.plan:
            raise rf_exceptions.ValidationError(
                {"resource": _("Resource must have a plan to report usage.")}
            )

        offering = resource.offering

        States = ResourceStates
        if resource.state not in (States.OK, States.UPDATING, States.TERMINATING):
            raise rf_exceptions.ValidationError(
                {"resource": _("Resource is not in valid state.")}
            )

        # save() records usage against the plan's offering, and a child
        # offering's resources take their plan from the parent: a type has to
        # exist on both, or save() would fail on it.
        valid_components = set(self.get_components_map(offering)) & set(
            self.get_components_map(resource.plan.offering)
        )
        daily_usages = attrs.get("daily_usages") or []
        actual_components = {usage["type"] for usage in attrs["usages"]} | {
            usage["type"] for usage in daily_usages
        }

        invalid_components = ", ".join(sorted(actual_components - valid_components))

        if invalid_components:
            raise rf_exceptions.ValidationError(
                _("These components are invalid: %s.") % invalid_components
            )

        # Validate date field for service providers
        date_value = attrs.get("date")
        if date_value:
            # Prevent submitting usage for future dates
            now = timezone.now()
            if date_value > now:
                raise rf_exceptions.ValidationError(
                    {
                        "date": _(
                            "Cannot submit usage for future dates. Date must be current date or earlier."
                        )
                    }
                )

        if date_value and not has_staff_access(self.context["request"]):
            # Check if user is service provider for the resource's offering
            if has_permission_on_any_source(
                self.context["request"],
                PermissionEnum.SET_RESOURCE_USAGE,
                resource.offering,
                PROVIDER_USAGE_SOURCES,
                binding_on_path=True,
            ):
                # Check if date is in the current billing period
                current_billing_period = core_utils.month_start(timezone.now())
                date_billing_period = core_utils.month_start(date_value)

                # If date is in a past billing period (historical backfilling),
                # only allow for display-only components (limit-based and prepaid)
                if date_billing_period < current_billing_period:
                    if not self._is_backfillable_component_usage(attrs):
                        raise rf_exceptions.ValidationError(
                            {"date": PAST_PERIOD_BACKFILL_ERROR}
                        )
                # If date is in current billing period, allow for all component types
                # (service provider is just specifying the measurement timestamp)
            else:
                raise rf_exceptions.ValidationError(
                    {
                        "date": _(
                            "Only staff users and service providers can specify date for backfilling."
                        )
                    }
                )

        if daily_usages:
            self._validate_daily_usages(resource, daily_usages)
        self._validate_monthly_usages_have_no_days(attrs, resource, daily_usages)

        return attrs

    def _validate_daily_usages(self, resource, daily_usages):
        components_map = self.get_components_map(resource.plan.offering)
        today = spending_limits.utc_today()
        current_month = today.replace(day=1)
        seen = set()
        for usage in daily_usages:
            component = components_map[usage["type"]]
            if (
                billing_mode.resolve_component(component, resource.plan).billing_type
                != BillingTypes.USAGE
            ):
                raise rf_exceptions.ValidationError(
                    {
                        "daily_usages": _(
                            "Daily usage is only accepted for usage-based "
                            "components; %s is not one."
                        )
                        % usage["type"]
                    }
                )
            key = (usage["type"], usage["date"])
            if key in seen:
                raise rf_exceptions.ValidationError(
                    {
                        "daily_usages": _("%(type)s is reported twice for %(date)s.")
                        % {"type": usage["type"], "date": usage["date"]}
                    }
                )
            seen.add(key)
            if usage["date"] > today:
                raise rf_exceptions.ValidationError(
                    {"daily_usages": _("Cannot submit usage for future dates.")}
                )
            if usage["date"] < current_month and not self._can_backfill_day(
                resource, usage["date"]
            ):
                raise rf_exceptions.ValidationError(
                    {
                        "daily_usages": _(
                            "Usage of a past month can only be reported by staff, "
                            "or by the service provider while that month's invoice "
                            "can still change."
                        )
                    }
                )

    def _can_backfill_day(self, resource, day):
        # The same rule as for a dated monthly report of a usage-based component.
        request = self.context["request"]
        if has_staff_access(request):
            return True
        return has_permission_on_any_source(
            request,
            PermissionEnum.SET_RESOURCE_USAGE,
            resource.offering,
            PROVIDER_USAGE_SOURCES,
            binding_on_path=True,
        ) and has_mutable_invoice_for_period(resource, day)

    def _validate_monthly_usages_have_no_days(self, attrs, resource, daily_usages):
        """A month total would be overwritten by the next report of its days."""
        if not attrs["usages"]:
            return
        components_map = self.get_components_map(resource.plan.offering)
        date_value = attrs.get("date") or timezone.now()
        billing_period = core_utils.month_start(timezone.localtime(date_value)).date()
        reported_days = {
            usage["type"]
            for usage in daily_usages
            if usage["date"].replace(day=1) == billing_period
        }
        for usage in attrs["usages"]:
            component = components_map[usage["type"]]
            if usage["type"] in reported_days or daily_usage.has_daily_usage(
                resource, component, billing_period
            ):
                raise rf_exceptions.ValidationError(
                    {
                        "usages": _(
                            "Usage of %(type)s for %(month)s is reported per day; "
                            "report it in daily_usages instead."
                        )
                        % {
                            "type": usage["type"],
                            "month": billing_period.strftime("%Y-%m"),
                        }
                    }
                )

    def save(self):
        plan_period = self.validated_data.get("plan_period")
        resource = (
            plan_period and plan_period.resource or self.validated_data.get("resource")
        )

        components_map = self.get_components_map(resource.plan.offering)
        now = self.validated_data.get("date", timezone.now())
        local_now = timezone.localtime(now)
        billing_period = core_utils.month_start(local_now)
        user: User = self.context["request"].user
        if user.is_anonymous:
            user = None

        for usage in self.validated_data["usages"]:
            amount = usage["amount"]
            description = usage.get("description", "")
            component = components_map[usage["type"]]
            missing_usage_policy = usage["missing_usage_policy"]
            if not plan_period:
                plan_period = utils.get_plan_period_for_billing(resource, now)
            effective = billing_mode.resolve_component(
                component, plan_period.plan if plan_period else resource.plan
            )
            if effective.billing_type == BillingTypes.USAGE:
                component.validate_amount(resource, amount, now)
            month_rows = models.ComponentUsage.objects.filter(
                resource=resource,
                component=component,
                billing_period=billing_period,
            )
            month_rows.update(missing_usage_policy=MissingUsagePolicies.NONE)

            # One row per plan; a legacy row without a period is adopted,
            # rows of other plans are never touched.
            existing = utils._get_current_usage_row(
                resource, component, billing_period, plan_period
            )
            row_amount = amount
            if effective.billing_type == BillingTypes.USAGE:
                # The report is the month's total. Rows of other plans stay
                # frozen at their value (they are invoiced at that plan's
                # prices), so this plan's row holds the remainder.
                others = month_rows.exclude(plan_period__isnull=True)
                if existing is not None:
                    others = others.exclude(pk=existing.pk)
                if plan_period is not None:
                    others = others.exclude(plan_period__plan=plan_period.plan)
                total = others.aggregate(total=Sum("usage"))["total"] or 0
                row_amount = max(Decimal(0), Decimal(amount) - total)
            if existing:
                existing.plan_period = plan_period
                existing.usage = row_amount
                existing.date = now
                existing.description = description
                existing.missing_usage_policy = missing_usage_policy
                existing.modified_by = user
                existing.save()
                usage = existing
                created = False
            else:
                usage = models.ComponentUsage.objects.create(
                    resource=resource,
                    component=component,
                    plan_period=plan_period,
                    billing_period=billing_period,
                    usage=row_amount,
                    date=now,
                    description=description,
                    missing_usage_policy=missing_usage_policy,
                    modified_by=user,
                )
                created = True
            if created:
                logger.info(
                    f"Usage has been created for {resource}, component: {component.type}, value: {amount}"
                )
            else:
                logger.info(
                    f"Usage has been updated for {resource}, component: {component.type}, value: {amount}"
                )

        daily_amounts = {}
        for usage in self.validated_data.get("daily_usages") or []:
            daily_amounts.setdefault(usage["type"], {})[usage["date"]] = usage["amount"]
        for component_type, amounts in daily_amounts.items():
            daily_usage.record(
                resource, components_map[component_type], amounts, user, timezone.now()
            )
            logger.info(
                f"Daily usage has been recorded for {resource}, component: "
                f"{component_type}, days: {len(amounts)}"
            )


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


class ServiceProviderProjectGroupOfferingSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()


class ProjectPosixGroupSerializer(serializers.Serializer):
    """One POSIX group GID assigned to a project (read-only rollup).

    ``provider_project_group`` rows are the project's groups at a service
    provider: they belong to no single offering, may have no GID yet, and carry
    the group fields below, which the other kinds leave empty.
    """

    kind = serializers.ChoiceField(
        choices=["project_group", "role_group", "provider_project_group"]
    )
    gid = serializers.IntegerField(allow_null=True)
    offering_uuid = serializers.CharField(allow_null=True)
    offering_name = serializers.CharField(allow_null=True)
    provider_name = serializers.CharField()
    role = serializers.CharField(allow_null=True)
    scope_type = serializers.CharField(allow_null=True)
    scope_name = serializers.CharField(allow_null=True)
    scope_uuid = serializers.CharField(allow_null=True)
    group_uuid = serializers.CharField(allow_null=True, default=None)
    group_name = serializers.CharField(allow_null=True, default=None)
    service_provider_uuid = serializers.CharField(allow_null=True, default=None)
    in_use = serializers.BooleanField(allow_null=True, default=None)
    offerings = ServiceProviderProjectGroupOfferingSerializer(many=True, default=list)
    members = serializers.ListField(child=serializers.CharField(), default=list)
    member_count = serializers.IntegerField(allow_null=True, default=None)


class OfferingUserPosixGroupSerializer(serializers.Serializer):
    """A project group GID an offering user belongs to (read-only)."""

    kind = serializers.ChoiceField(choices=["project_group", "provider_project_group"])
    group_name = serializers.CharField(allow_null=True)
    service_provider_name = serializers.CharField(allow_null=True)
    gid = serializers.IntegerField()
    offering_name = serializers.CharField()
    project_name = serializers.CharField(allow_null=True)
    project_uuid = serializers.CharField(allow_null=True)
    customer_name = serializers.CharField(allow_null=True)
    customer_uuid = serializers.CharField(allow_null=True)
    project_accessible = serializers.BooleanField()
    pool_uuid = serializers.CharField(allow_null=True)
    pool_scope = serializers.CharField(allow_null=True)


class PosixSharingOfferingSerializer(serializers.Serializer):
    """An offering that uses a shared POSIX identity (read-only)."""

    uuid = serializers.CharField()
    name = serializers.CharField()


class OfferingUserPosixAllocationSerializer(serializers.Serializer):
    """An offering user's POSIX identifier and the pool it came from (read-only).

    ``namespace`` is ``uid`` or ``gid``; ``pool_*`` / ``scope_*`` are null when
    the value is not tracked by a POSIX ID pool. ``shared_with_offerings`` lists
    the user's other offerings that resolve to the same pool and therefore carry
    the very same value.
    """

    namespace = serializers.CharField()
    value = serializers.IntegerField()
    pool_uuid = serializers.CharField(allow_null=True)
    scope = serializers.CharField(allow_null=True)
    scope_name = serializers.CharField(allow_null=True)
    shared_with_offerings = PosixSharingOfferingSerializer(many=True)


class UserPosixIdentitySerializer(serializers.Serializer):
    """One of a user's POSIX identifiers, consolidated across their accounts.

    One row per ``(pool, namespace, value)``: a UID allocated once for the user
    is reported once, with ``offerings`` naming every account that uses it.
    ``offering_name`` / ``offering_uuid`` repeat the first of those for clients
    written against the previous one-row-per-offering shape; they are deprecated
    and go away once those clients read ``offerings``.
    ``namespace`` is ``uid`` or ``gid``; ``context`` holds the project name for
    group GIDs. ``pool_uuid`` / ``pool_scope`` are null when the value is not
    tracked by a pool.
    """

    namespace = serializers.CharField()
    value = serializers.IntegerField()
    context = serializers.CharField(allow_null=True)
    pool_uuid = serializers.CharField(allow_null=True)
    pool_scope = serializers.CharField(allow_null=True)
    offerings = PosixSharingOfferingSerializer(many=True)
    offering_name = serializers.CharField(
        allow_null=True,
        help_text="Deprecated: the first entry of 'offerings'. The endpoint "
        "used to return one row per offering; read 'offerings' instead.",
    )
    offering_uuid = serializers.CharField(
        allow_null=True,
        help_text="Deprecated: the first entry of 'offerings'. Read "
        "'offerings' instead.",
    )


class OfferingUserPosixAttributesSerializer(serializers.Serializer):
    """Per-user overrides for the GLAuth/LDAP POSIX attributes that the offering
    otherwise derives from its defaults / the range allocator."""

    login_shell = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Login shell for this account (LDAP loginShell).",
    )
    home_directory = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Home directory for this account (LDAP homeDirectory).",
    )
    uidnumber = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=models.PosixIdPool.MIN_ID,
        max_value=models.PosixIdPool.MAX_ID,
        help_text=(
            "Override the account's UID. The value must fall within the "
            "offering's resolved POSIX ID pool and is rejected with 400 if it "
            "is out of range or already held by another active identity."
        ),
    )
    primarygroup = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=models.PosixIdPool.MIN_ID,
        max_value=models.PosixIdPool.MAX_ID,
        help_text=(
            "Override the account's primary GID, under the same pool-range "
            "and uniqueness rules as uidnumber."
        ),
    )

    # login_shell and home_directory sync to LDAP and are consumed by downstream
    # site agents in a root context; reuse the shared safe-absolute-path
    # validator (see ``validate_posix_path``).
    def validate_login_shell(self, value):
        return validate_posix_path(value, "Login shell")

    def validate_home_directory(self, value):
        return validate_posix_path(value, "Home directory")

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError(
                "Provide at least one of login_shell, home_directory, "
                "uidnumber or primarygroup."
            )
        return attrs


class OfferingUserPosixUpdateResponseSerializer(serializers.Serializer):
    """Response of the set_posix_attributes action: the POSIX ids now stored
    for the account plus any non-fatal advisories about the accepted values (a
    reserved id - 65534 or 65535 - or a value of 2^31 or above). Out-of-range
    and already-allocated values are rejected with 400, not warned about."""

    uidnumber = serializers.IntegerField(
        allow_null=True,
        required=False,
        help_text="The UID now stored for the account.",
    )
    primarygroup = serializers.IntegerField(
        allow_null=True,
        required=False,
        help_text="The primary GID now stored for the account.",
    )
    warnings = serializers.ListField(
        child=serializers.CharField(),
        default=list,
        help_text=(
            "Non-fatal advisories about the accepted values: a reserved POSIX "
            "id (65534 or 65535) or a value of 2^31 or above. Out-of-range "
            "and already-allocated values are rejected with 400 instead."
        ),
    )


class UserProfileAttributeFieldsMixin(serializers.Serializer):
    """
    Read-only ``user_<attr>`` fields for the personal-data attributes an
    offering may expose to its service provider (OfferingUserAttributeConfig).

    Sources are relative to an object with a ``user`` attribute, so the mixin
    serves both offering users and user role grants. Username, full name and
    email are declared by the serializers themselves.
    """

    # Extended profile attributes
    user_phone_number = serializers.ReadOnlyField(source="user.phone_number")
    user_organization = serializers.ReadOnlyField(source="user.organization")
    user_job_title = serializers.ReadOnlyField(source="user.job_title")
    user_affiliations = serializers.ListField(
        child=serializers.CharField(),
        source="user.affiliations",
        read_only=True,
        help_text="Person's affiliation within organization such as student, faculty, staff.",
    )

    # User profile attributes
    user_gender = serializers.ReadOnlyField(source="user.gender")
    user_personal_title = serializers.ReadOnlyField(source="user.personal_title")
    user_place_of_birth = serializers.ReadOnlyField(source="user.place_of_birth")
    user_address = serializers.ReadOnlyField(source="user.address")
    user_country_of_residence = serializers.ReadOnlyField(
        source="user.country_of_residence"
    )
    user_nationality = serializers.ReadOnlyField(source="user.nationality")
    user_nationalities = serializers.ListField(
        child=serializers.CharField(),
        source="user.nationalities",
        read_only=True,
        help_text="List of all citizenships (ISO 3166-1 alpha-2 codes)",
    )
    user_organization_country = serializers.ReadOnlyField(
        source="user.organization_country"
    )
    user_organization_type = serializers.ReadOnlyField(source="user.organization_type")
    user_organization_registry_code = serializers.ReadOnlyField(
        source="user.organization_registry_code"
    )
    user_organization_vat_code = serializers.ReadOnlyField(
        source="user.organization_vat_code"
    )
    user_organization_address = serializers.ReadOnlyField(
        source="user.organization_address"
    )
    user_eduperson_assurance = serializers.ListField(
        child=serializers.CharField(),
        source="user.eduperson_assurance",
        read_only=True,
        help_text="REFEDS assurance profile URIs from identity provider",
    )

    # Legal and identity attributes
    user_civil_number = serializers.ReadOnlyField(source="user.civil_number")
    user_birth_date = serializers.ReadOnlyField(source="user.birth_date")
    user_identity_source = serializers.ReadOnlyField(source="user.identity_source")
    user_uid_number = serializers.ReadOnlyField(source="user.uid_number")
    user_primary_gid = serializers.ReadOnlyField(source="user.primary_gid")

    # Identity Bridge attributes
    user_active_isds = serializers.ListField(
        child=serializers.CharField(),
        source="user.active_isds",
        read_only=True,
        help_text=(
            "List of ISDs that have asserted this user exists. "
            "User is deactivated when this becomes empty."
        ),
    )


# Who OfferingUserSerializer.create lets create an account: the permission held
# on the organization, or its service provider, of the offering the request
# names. Change the two together.
CREATES_OFFERING_USER = access.permission(
    PermissionEnum.CREATE_OFFERING_USER,
    ["offering.customer", "offering.customer.serviceprovider"],
)

# Who OfferingUserSerializer.update and OfferingUserUpdateRestrictionSerializer
# let change an account. Change them together.
UPDATES_OFFERING_USER = access.permission(
    PermissionEnum.UPDATE_OFFERING_USER, ["offering.customer", "offering"]
)


class OfferingUserSerializer(
    UserProfileAttributeFieldsMixin,
    core_serializers.RestrictedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    """
    Serializer for OfferingUser that exposes user attributes based on
    per-offering configuration (OfferingUserAttributeConfig).

    All user attribute fields are defined in the schema for SDK generation.
    At runtime, fields are filtered based on the offering's configuration,
    supporting GDPR compliance by exposing only declared personal data.
    """

    offering = serializers.HyperlinkedRelatedField(
        queryset=models.Offering.objects.all(),
        view_name="marketplace-provider-offering-detail",
        lookup_field="uuid",
        required=False,
    )
    offering_uuid = serializers.SlugRelatedField(
        queryset=models.Offering.objects.all(), slug_field="uuid", required=False
    )
    offering_name = serializers.ReadOnlyField(source="offering.name")
    user = serializers.HyperlinkedRelatedField(
        queryset=User.objects.all(),
        view_name="user-detail",
        lookup_field="uuid",
        required=False,
    )
    user_uuid = serializers.SlugRelatedField(
        queryset=User.objects.all(), slug_field="uuid", required=False
    )

    # Core user attributes (controlled by OfferingUserAttributeConfig)
    user_username = serializers.ReadOnlyField(source="user.username")
    user_full_name = serializers.ReadOnlyField(source="user.full_name")
    user_first_name = serializers.ReadOnlyField(source="user.first_name")
    user_last_name = serializers.ReadOnlyField(source="user.last_name")
    user_email = serializers.ReadOnlyField(source="user.email")

    customer_uuid = serializers.UUIDField(
        read_only=True, source="offering.customer.uuid"
    )
    customer_name = serializers.ReadOnlyField(source="offering.customer.name")
    # Not part of OfferingUserAttributeConfig: account status, not personal data.
    # Deactivating the Waldur user does not change this offering user's state.
    user_is_active = serializers.BooleanField(
        source="user.is_active",
        read_only=True,
        help_text=(
            "Whether the Waldur account is active. Deactivating the account "
            "does not change this offering user's state."
        ),
    )
    is_restricted = serializers.ReadOnlyField()
    state = serializers.SerializerMethodField()
    runtime_state = serializers.ChoiceField(
        choices=OfferingUserRuntimeStates.VALUES, read_only=True
    )
    service_provider_comment = serializers.ReadOnlyField()
    service_provider_comment_url = serializers.ReadOnlyField()
    # The provider account this one reads through, when the provider shares
    # accounts across its offerings; null for a per-offering account. Facts
    # about the account, not personal data, so never hidden by the offering's
    # user attribute configuration.
    service_provider_account_uuid = serializers.UUIDField(
        source="service_provider_account.uuid", read_only=True, allow_null=True
    )
    service_provider_account_username = serializers.CharField(
        source="service_provider_account.username", read_only=True, allow_null=True
    )
    has_consent = serializers.SerializerMethodField()
    requires_reconsent = serializers.SerializerMethodField()
    offering_has_active_tos = serializers.SerializerMethodField()
    has_compliance_checklist = serializers.SerializerMethodField()
    has_initial_password = serializers.SerializerMethodField()
    consent_data = serializers.SerializerMethodField()
    is_profile_complete = serializers.SerializerMethodField()
    missing_profile_attributes = serializers.SerializerMethodField()
    uidnumber = serializers.SerializerMethodField()
    primarygroup = serializers.SerializerMethodField()
    login_shell = serializers.SerializerMethodField()
    home_directory = serializers.SerializerMethodField()

    # Extra serializer fields exposed/hidden together with their parent attribute.
    # When expose_full_name is enabled, first/last name are also exposed.
    USER_ATTRIBUTE_EXTRA_FIELDS = {
        "full_name": {"user_first_name", "user_last_name"},
    }

    USER_ATTRIBUTE_FIELD_MAP = {
        "username": "user_username",
        "full_name": "user_full_name",
        "email": "user_email",
        "phone_number": "user_phone_number",
        "organization": "user_organization",
        "job_title": "user_job_title",
        "affiliations": "user_affiliations",
        "gender": "user_gender",
        "personal_title": "user_personal_title",
        "place_of_birth": "user_place_of_birth",
        "address": "user_address",
        "country_of_residence": "user_country_of_residence",
        "nationality": "user_nationality",
        "nationalities": "user_nationalities",
        "organization_country": "user_organization_country",
        "organization_type": "user_organization_type",
        "organization_registry_code": "user_organization_registry_code",
        "organization_vat_code": "user_organization_vat_code",
        "organization_address": "user_organization_address",
        "eduperson_assurance": "user_eduperson_assurance",
        "civil_number": "user_civil_number",
        "birth_date": "user_birth_date",
        "identity_source": "user_identity_source",
        "active_isds": "user_active_isds",
        "uid_number": "user_uid_number",
        "primary_gid": "user_primary_gid",
    }

    class Meta:
        model = models.OfferingUser
        fields = (
            "url",
            "uuid",
            "user",
            "offering",
            "username",
            "offering_uuid",
            "offering_name",
            "user_uuid",
            # Core user attributes
            "user_username",
            "user_full_name",
            "user_first_name",
            "user_last_name",
            "user_email",
            # Extended profile attributes
            "user_phone_number",
            "user_organization",
            "user_job_title",
            "user_affiliations",
            # User profile attributes
            "user_gender",
            "user_personal_title",
            "user_place_of_birth",
            "user_address",
            "user_country_of_residence",
            "user_nationality",
            "user_nationalities",
            "user_organization_country",
            "user_organization_type",
            "user_organization_registry_code",
            "user_organization_vat_code",
            "user_organization_address",
            "user_eduperson_assurance",
            # Legal and identity attributes
            "user_civil_number",
            "user_birth_date",
            "user_identity_source",
            "user_uid_number",
            "user_primary_gid",
            # Identity Bridge attributes
            "user_active_isds",
            # Other fields
            "created",
            "modified",
            "customer_uuid",
            "customer_name",
            "user_is_active",
            "is_restricted",
            "state",
            "runtime_state",
            "service_provider_comment",
            "service_provider_comment_url",
            "service_provider_account_uuid",
            "service_provider_account_username",
            "has_consent",
            "requires_reconsent",
            "offering_has_active_tos",
            "has_compliance_checklist",
            "has_initial_password",
            "consent_data",
            "is_profile_complete",
            "missing_profile_attributes",
            "uidnumber",
            "primarygroup",
            "login_shell",
            "home_directory",
        )
        extra_kwargs = dict(
            url={
                "lookup_field": "uuid",
                "view_name": "marketplace-offering-user-detail",
            },
        )

    @extend_schema_field(serializers.ChoiceField(choices=OfferingUserStates.VALUES))
    def get_state(self, offering_user: models.OfferingUser) -> OfferingUserStatesType:
        return offering_user.get_state_display()

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_uidnumber(self, offering_user: models.OfferingUser):
        return (offering_user.backend_metadata or {}).get("uidnumber")

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_primarygroup(self, offering_user: models.OfferingUser):
        return (offering_user.backend_metadata or {}).get("primarygroup")

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_login_shell(self, offering_user: models.OfferingUser):
        return (offering_user.backend_metadata or {}).get("loginShell")

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_home_directory(self, offering_user: models.OfferingUser):
        return (offering_user.backend_metadata or {}).get("homeDir")

    def validate(self, attrs):
        """Refuse writes to fields a provider account owns.

        On a backed account the columns here are a cache of the provider account,
        kept so filtering and ordering keep working. Writing to them directly
        would be silently undone the next time the parent propagates, so say so
        rather than accepting an edit that will not stick.
        """
        instance = self.instance
        if instance is not None and instance.is_provider_backed:
            delegated = {"username"} & set(attrs)
            if delegated:
                raise serializers.ValidationError(
                    {
                        field: _(
                            "This account is owned by the service provider account "
                            "%(uuid)s. Change it there instead; every offering "
                            "account of this user at the provider follows it."
                        )
                        % {"uuid": instance.service_provider_account.uuid.hex}
                        for field in delegated
                    }
                )
        return super().validate(attrs)

    def to_internal_value(self, data):
        # Pre-process data to convert UUID fields to URL fields before field validation
        if self.instance is None:  # Only for creation
            data = data.copy() if hasattr(data, "copy") else dict(data)

            for url_field, uuid_field in (
                ("offering", "offering_uuid"),
                ("user", "user_uuid"),
            ):
                url_provided = url_field in data and data[url_field] is not None
                uuid_provided = uuid_field in data and data[uuid_field] is not None

                if url_provided and uuid_provided:
                    raise serializers.ValidationError(
                        {
                            "non_field_errors": [
                                f"Cannot specify both '{url_field}' URL and '{uuid_field}'. Use one or the other."
                            ]
                        }
                    )

                if not url_provided and not uuid_provided:
                    raise serializers.ValidationError(
                        {
                            "non_field_errors": [
                                f"Either '{url_field}' URL or '{uuid_field}' is required."
                            ]
                        }
                    )

                # If UUID field is provided, convert to URL field format
                if uuid_provided and not url_provided:
                    # Get the field instance to resolve the UUID to the actual object
                    uuid_field_instance = self.fields[uuid_field]
                    url_field_instance = self.fields[url_field]
                    try:
                        # Resolve the UUID to the actual object
                        obj = uuid_field_instance.to_internal_value(data[uuid_field])
                        # Generate the URL for this object
                        request = self.context.get("request")
                        url = url_field_instance.get_url(
                            obj, url_field_instance.view_name, request, format=None
                        )
                        # Remove UUID field and set the URL
                        data.pop(uuid_field)
                        data[url_field] = url
                    except Exception as e:
                        raise serializers.ValidationError({uuid_field: str(e)})

        return super().to_internal_value(data)

    def _has_active_terms_of_service(self, offering) -> bool:
        """Check if offering has active ToS using prefetched data."""
        # Use prefetched terms_of_service_configs to avoid N+1 query
        if (
            hasattr(offering, "_prefetched_objects_cache")
            and "terms_of_service_configs" in offering._prefetched_objects_cache
        ):
            return any(tos.is_active for tos in offering.terms_of_service_configs.all())
        # Fall back to model method if not prefetched
        return offering.has_terms_of_service()

    def _get_active_tos(self, offering):
        """Get active ToS using prefetched data."""
        # Use prefetched terms_of_service_configs to avoid N+1 query
        if (
            hasattr(offering, "_prefetched_objects_cache")
            and "terms_of_service_configs" in offering._prefetched_objects_cache
        ):
            for tos in offering.terms_of_service_configs.all():
                if tos.is_active:
                    return tos
            return None
        # Fall back to query if not prefetched
        return offering.terms_of_service_configs.filter(is_active=True).first()

    def _get_user_consent(self, offering, user):
        """Get user consent using prefetched data."""
        # Use prefetched user_consents to avoid N+1 query
        if (
            hasattr(offering, "_prefetched_objects_cache")
            and "user_consents" in offering._prefetched_objects_cache
        ):
            for consent in offering.user_consents.all():
                if consent.user_id == user.id and consent.revocation_date is None:
                    return consent
            return None
        # Fall back to model method if not prefetched
        return offering.check_user_consent(user)

    def _get_enforce_consent_config(self) -> bool:
        """Get ENFORCE_USER_CONSENT_FOR_OFFERINGS config with request-level caching."""
        request = self.context.get("request")
        if request and hasattr(request, "_enforce_user_consent_cached"):
            return request._enforce_user_consent_cached
        value = config.ENFORCE_USER_CONSENT_FOR_OFFERINGS
        if request:
            request._enforce_user_consent_cached = value
        return value

    def get_has_consent(self, obj) -> bool:
        """Check if the user has active consent for this offering."""
        if not self._has_active_terms_of_service(obj.offering):
            return False
        consent = self._get_user_consent(obj.offering, obj.user)
        return consent is not None

    def get_requires_reconsent(self, obj) -> bool:
        """Check if the user needs to re-consent due to ToS changes."""
        consent = self._get_user_consent(obj.offering, obj.user)
        if not consent:
            return False

        active_tos = self._get_active_tos(obj.offering)
        if not active_tos or not active_tos.requires_reconsent:
            return False
        return active_tos.version != consent.version

    @extend_schema_field(serializers.BooleanField())
    def get_offering_has_active_tos(self, obj) -> bool:
        return self._has_active_terms_of_service(obj.offering)

    def get_has_initial_password(self, offering_user) -> bool:
        """Whether the site agent stored an initial password the user can reveal."""
        return bool(offering_user.initial_password_ciphertext)

    def get_has_compliance_checklist(self, offering_user) -> bool:
        """Check if the offering user has a connected compliance checklist completion."""
        # Check if the offering has compliance requirements
        if not offering_user.offering.compliance_checklist:
            return False

        # Use cached data if available to avoid N+1 queries
        if hasattr(offering_user, "_compliance_completion_exists"):
            return offering_user._compliance_completion_exists

        # Fall back to individual query if not pre-loaded
        offering_user_ct = ContentType.objects.get_for_model(offering_user)
        return checklist_models.ChecklistCompletion.objects.filter(
            scope_content_type=offering_user_ct,
            scope_object_id=offering_user.id,
            checklist=offering_user.offering.compliance_checklist,
        ).exists()

    @extend_schema_field(
        serializers.DictField(
            allow_null=True,
            child=serializers.CharField(),
            help_text="User consent data including uuid, version, and agreement_date",
        )
    )
    def get_consent_data(self, obj):
        """Get the user's consent data for this offering."""
        if not self._get_enforce_consent_config():
            return None

        if not self._has_active_terms_of_service(obj.offering):
            return None

        # Use prefetched user_consents - note: we need any consent for the user,
        # not just active ones, so we iterate through all and find by user
        consent = None
        if (
            hasattr(obj.offering, "_prefetched_objects_cache")
            and "user_consents" in obj.offering._prefetched_objects_cache
        ):
            for c in obj.offering.user_consents.all():
                if c.user_id == obj.user.id:
                    consent = c
                    break
        else:
            consent = obj.offering.user_consents.filter(user=obj.user).first()
        if not consent:
            return None

        return {
            "uuid": str(consent.uuid),
            "version": consent.version,
            "agreement_date": (
                consent.agreement_date.isoformat() if consent.agreement_date else None
            ),
        }

    def _get_missing_attributes(self, obj):
        """Get missing profile attributes for this offering user, with caching."""
        exposed_attributes = self._get_exposed_attributes_cached(obj.offering)
        return utils.get_missing_profile_attributes(obj.user, exposed_attributes)

    @extend_schema_field(serializers.BooleanField())
    def get_is_profile_complete(self, obj) -> bool:
        """Whether the user has filled all exposed attributes for this offering."""
        return len(self._get_missing_attributes(obj)) == 0

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_missing_profile_attributes(self, obj) -> list[str]:
        """List of attribute names the user still needs to fill in."""
        return self._get_missing_attributes(obj)

    def get_fields(self):
        """
        Filter user attribute fields based on OfferingUserAttributeConfig.

        During schema generation (swagger_fake_view), all fields are included.
        At runtime, only fields enabled in the offering's config are included.
        """
        request = self.context["request"]
        fields = super().get_fields()

        # Handle UUID field conversion for safe methods
        if request.method in SAFE_METHODS:
            if "user_uuid" in fields:
                fields["user_uuid"] = serializers.UUIDField(source="user.uuid")
            if "offering_uuid" in fields:
                fields["offering_uuid"] = serializers.UUIDField(source="offering.uuid")

        # Skip attribute filtering during schema generation - show all fields in OpenAPI/SDK
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        # For detail views with a single instance, filter fields at schema level
        # For list views, filtering happens in to_representation() per-instance
        if self.instance and not isinstance(self.instance, list):
            # Get exposed attributes from the offering's config
            exposed_attributes = (
                models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(
                    self.instance.offering
                )
            )

            # Get serializer field names to keep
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

    def _get_default_offering_user_attributes_cached(self):
        """Get DEFAULT_OFFERING_USER_ATTRIBUTES config with request-level caching."""
        request = self.context.get("request")
        if request and hasattr(request, "_default_offering_user_attrs_cached"):
            return request._default_offering_user_attrs_cached
        value = config.DEFAULT_OFFERING_USER_ATTRIBUTES or [
            "username",
            "full_name",
            "email",
        ]
        if request:
            request._default_offering_user_attrs_cached = value
        return value

    def _get_exposed_attributes_cached(self, offering):
        """Get exposed attributes for an offering with request-level caching."""
        request = self.context.get("request")
        cache_key = f"_offering_exposed_attrs_{offering.id}"

        if request and hasattr(request, cache_key):
            return getattr(request, cache_key)

        # Try to get from offering's config, fallback to cached default
        try:
            exposed_attributes = offering.user_attribute_config.get_exposed_fields()
        except models.OfferingUserAttributeConfig.DoesNotExist:
            exposed_attributes = self._get_default_offering_user_attributes_cached()

        if request:
            setattr(request, cache_key, exposed_attributes)

        return exposed_attributes

    def to_representation(self, instance):
        """
        Filter user attributes based on offering config during serialization.

        This ensures proper filtering for list views where different offerings
        may have different attribute configurations.
        """
        data = super().to_representation(instance)

        # Skip filtering during schema generation
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return data

        # Get exposed attributes for this specific offering (cached per request)
        exposed_attributes = self._get_exposed_attributes_cached(instance.offering)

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

        # Remove non-exposed user attribute fields from the output
        all_user_attribute_fields = set(self.USER_ATTRIBUTE_FIELD_MAP.values())
        for extra in self.USER_ATTRIBUTE_EXTRA_FIELDS.values():
            all_user_attribute_fields.update(extra)
        fields_to_remove = all_user_attribute_fields - exposed_serializer_fields

        for field_name in fields_to_remove:
            if field_name in data:
                del data[field_name]

        return data

    def create(self, validated_data):
        request = self.context["request"]
        offering: models.Offering = validated_data["offering"]

        if not has_permission_on_any_source(
            request,
            PermissionEnum.CREATE_OFFERING_USER,
            offering,
            ["customer", "customer.serviceprovider"],
        ):
            raise rf_exceptions.PermissionDenied()

        if not offering.plugin_options.get("service_provider_can_create_offering_user"):
            raise rf_exceptions.ValidationError(
                _("It is not allowed to create users for current offering.")
            )

        # Through the shared creator, so an offering in provider scope gets a
        # backed account here too. Creating the row directly would insert an
        # unbacked one, which is the divergence provider scope exists to
        # remove -- and this is the one public route into it.
        instance, created = utils.create_offering_user(
            validated_data["user"],
            offering,
            username=validated_data.get("username"),
        )
        if not created:
            raise rf_exceptions.ValidationError(
                _("An account for this user on this offering already exists.")
            )

        # Set state to OK for backward compatibility when username is provided during creation
        if (
            instance.username
            and instance.state == OfferingUserStates.CREATION_REQUESTED
        ):
            instance.set_ok()
            instance.save(update_fields=["state"])

        return instance

    def update(self, instance: models.OfferingUser, validated_data):
        request = self.context["request"]
        offering = instance.offering

        if not has_permission_on_any_source(
            request,
            PermissionEnum.UPDATE_OFFERING_USER,
            offering,
            ["*", "customer"],
            binding_on_path=True,
        ):
            raise rf_exceptions.PermissionDenied()

        instance = super().update(instance, validated_data)

        return instance


class ProviderUsernameCandidateSerializer(serializers.Serializer):
    """One username competing to survive adoption, with the evidence for choosing it."""

    username = serializers.CharField()
    offering_count = serializers.IntegerField()
    offering_uuids = serializers.ListField(child=serializers.CharField())
    has_active_resources = serializers.BooleanField()
    home_directories = serializers.ListField(child=serializers.CharField())


class ProviderUsernameConflictSerializer(serializers.Serializer):
    """A user whose offering accounts disagree about their username."""

    user_uuid = serializers.CharField()
    user_username = serializers.CharField()
    user_full_name = serializers.CharField()
    candidates = ProviderUsernameCandidateSerializer(many=True)


class AdoptProviderAccountsSerializer(serializers.Serializer):
    """Surviving usernames for the users whose accounts disagree."""

    resolutions = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "User UUID (hex) to the username that survives adoption. Only needed "
            "for users reported by the 'username_conflicts' action."
        ),
    )


class AdoptProviderAccountsResponseSerializer(serializers.Serializer):
    adopted = serializers.IntegerField(help_text="Provider accounts created.")
    backed = serializers.IntegerField(
        help_text="Offering accounts now reading through a provider account."
    )


class ServiceProviderProjectGroupSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    """A provider's POSIX group for one project, as a directory writer reads it."""

    service_provider_uuid = serializers.ReadOnlyField(source="service_provider.uuid")
    service_provider_name = serializers.ReadOnlyField(
        source="service_provider.customer.name"
    )
    # Null once the project has been hard-deleted; the group stays.
    project_uuid = serializers.UUIDField(
        source="project.uuid", read_only=True, allow_null=True, format="hex"
    )
    project_name = serializers.CharField(
        source="project.name", read_only=True, allow_null=True
    )
    project_slug = serializers.CharField(
        source="project.slug", read_only=True, allow_null=True
    )
    customer_uuid = serializers.UUIDField(
        source="project.customer.uuid", read_only=True, allow_null=True, format="hex"
    )
    customer_name = serializers.CharField(
        source="project.customer.name", read_only=True, allow_null=True
    )
    customer_slug = serializers.CharField(
        source="project.customer.slug", read_only=True, allow_null=True
    )
    in_use = serializers.SerializerMethodField(
        help_text=_(
            "The project has a non-terminated resource on an offering of the "
            "provider. An unused group keeps its GID."
        )
    )
    offerings = serializers.SerializerMethodField(
        help_text=_(
            "The provider's offerings where the project has a non-terminated resource."
        )
    )
    members = serializers.SerializerMethodField(
        help_text=_(
            "Sorted usernames of the live accounts at the provider of the "
            "users holding an active role in the project."
        )
    )

    class Meta:
        model = models.ServiceProviderProjectGroup
        fields = (
            "url",
            "uuid",
            "name",
            "gid",
            "in_use",
            "service_provider_uuid",
            "service_provider_name",
            "project_uuid",
            "project_name",
            "project_slug",
            "customer_uuid",
            "customer_name",
            "customer_slug",
            "offerings",
            "members",
            "created",
            "modified",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-service-provider-project-group-detail",
            },
        }

    def _details(self, group) -> dict:
        details = self.context.get("group_details")
        if details is None or group.pk not in details:
            details = project_groups.describe([group])
        return details[group.pk]

    def get_in_use(self, group) -> bool:
        in_use = getattr(group, "in_use", None)
        if in_use is None:
            in_use = bool(self._details(group)["offerings"])
        return in_use

    @extend_schema_field(ServiceProviderProjectGroupOfferingSerializer(many=True))
    def get_offerings(self, group):
        return self._details(group)["offerings"]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_members(self, group):
        return self._details(group)["members"]


def _project_group_gid_field():
    return serializers.IntegerField(
        min_value=models.PosixIdPool.MIN_ID, max_value=models.PosixIdPool.MAX_ID
    )


def _allow_outside_range_field():
    return serializers.BooleanField(
        default=False,
        help_text=_(
            "Accept a GID outside the range project groups draw from, e.g. one "
            "a directory assigned before Waldur managed it."
        ),
    )


class ProjectGroupGidSerializer(serializers.Serializer):
    gid = _project_group_gid_field()
    allow_outside_range = _allow_outside_range_field()


def _resolve_adopt_project(service_provider, reference, request):
    try:
        return project_groups.resolve_project(service_provider, reference, request.user)
    except project_groups.ProjectNotAdoptable as exc:
        raise serializers.ValidationError(str(exc))


def _check_can_pin(service_provider, request):
    # Before any project lookup, so that nobody else learns which projects
    # exist or use the provider.
    if not project_groups.can_pin(request.user, service_provider):
        raise PermissionDenied()


class ProjectGroupEntrySerializer(serializers.Serializer):
    project = serializers.CharField(
        help_text=_(
            "Project UUID, or its slug when exactly one project with that slug "
            "has a resource or order at the service provider."
        )
    )
    gid = _project_group_gid_field()
    name = serializers.CharField(
        required=False,
        help_text=_(
            "Group name, matching ^[a-z_][a-z0-9_-]{0,31}$; derived from the "
            "project slug when omitted."
        ),
    )

    def validate_name(self, value):
        if not project_groups.is_valid_name(value):
            raise serializers.ValidationError(
                _(
                    "A group name must be 1-32 characters of lowercase letters, "
                    "digits, '_' and '-', starting with a letter or '_'."
                )
            )
        return value


class ServiceProviderProjectGroupCreateSerializer(ProjectGroupEntrySerializer):
    service_provider = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.ServiceProvider.objects.all()
    )
    allow_outside_range = _allow_outside_range_field()

    def validate(self, attrs):
        request = self.context["request"]
        _check_can_pin(attrs["service_provider"], request)
        try:
            attrs["project"] = _resolve_adopt_project(
                attrs["service_provider"], attrs["project"], request
            )
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({"project": exc.detail})
        return attrs


class ServiceProviderProjectGroupImportSerializer(serializers.Serializer):
    service_provider = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.ServiceProvider.objects.all()
    )
    groups = ProjectGroupEntrySerializer(many=True, allow_empty=False)
    allow_outside_range = _allow_outside_range_field()

    def validate(self, attrs):
        request = self.context["request"]
        _check_can_pin(attrs["service_provider"], request)
        errors = {}
        seen_projects = {}
        seen_gids = {}
        for index, entry in enumerate(attrs["groups"]):
            entry_errors = {}
            try:
                entry["project"] = _resolve_adopt_project(
                    attrs["service_provider"], entry["project"], request
                )
            except serializers.ValidationError as exc:
                entry_errors["project"] = exc.detail
            else:
                first = seen_projects.setdefault(entry["project"].pk, index)
                if first != index:
                    entry_errors["project"] = _(
                        "The project is already listed in entry %(first)s."
                    ) % {"first": first}
            first = seen_gids.setdefault(entry["gid"], index)
            if first != index:
                entry_errors["gid"] = _(
                    "GID %(gid)s is already listed in entry %(first)s."
                ) % {"gid": entry["gid"], "first": first}
            if entry_errors:
                errors[index] = entry_errors
        if errors:
            raise serializers.ValidationError({"groups": errors})
        return attrs


class AdoptableProjectSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(format="hex")
    name = serializers.CharField()
    slug = serializers.CharField()
    customer_uuid = serializers.UUIDField(source="customer.uuid", format="hex")
    customer_name = serializers.CharField(source="customer.name")
    group_name = serializers.CharField(
        allow_null=True,
        help_text=_("The project's group at the provider, if it has one."),
    )


class ServiceProviderAccountSerializer(
    core_serializers.RestrictedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    """A user's account at a service provider, shared by that provider's offerings."""

    # Read-only rather than writable: the endpoint has no create action, so the
    # only thing a writable identity field could do is re-parent an existing
    # account onto another provider or another person -- silently handing over
    # its username and POSIX identity.
    service_provider = serializers.HyperlinkedRelatedField(
        read_only=True,
        view_name="marketplace-service-provider-detail",
        lookup_field="uuid",
    )
    service_provider_uuid = serializers.ReadOnlyField(source="service_provider.uuid")
    service_provider_name = serializers.ReadOnlyField(
        source="service_provider.customer.name"
    )
    user = serializers.HyperlinkedRelatedField(
        read_only=True,
        view_name="user-detail",
        lookup_field="uuid",
    )
    user_uuid = serializers.ReadOnlyField(source="user.uuid")
    # Null unless every offering the account backs exposes the attribute to
    # the provider; see to_representation.
    user_username = serializers.CharField(
        source="user.username", read_only=True, allow_null=True
    )
    user_full_name = serializers.CharField(
        source="user.full_name", read_only=True, allow_null=True
    )
    user_email = serializers.CharField(
        source="user.email", read_only=True, allow_null=True
    )
    state = serializers.SerializerMethodField()
    uidnumber = serializers.SerializerMethodField()
    primarygroup = serializers.SerializerMethodField()
    login_shell = serializers.SerializerMethodField()
    home_directory = serializers.SerializerMethodField()
    offering_count = serializers.SerializerMethodField()
    # Restriction is enforced per offering -- the GLAuth rendering and the site
    # agent both read OfferingUser.is_restricted, and nothing consults the
    # provider account's copy. Exposing it as writable here would look like a
    # provider-wide switch that silently does nothing, so it is read-only until
    # something actually enforces it.
    is_restricted = serializers.BooleanField(read_only=True)

    class Meta:
        model = models.ServiceProviderAccount
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "service_provider",
            "service_provider_uuid",
            "service_provider_name",
            "user",
            "user_uuid",
            "user_username",
            "user_full_name",
            "user_email",
            "username",
            "state",
            "runtime_state",
            "is_restricted",
            "service_provider_comment",
            "service_provider_comment_url",
            "uidnumber",
            "primarygroup",
            "login_shell",
            "home_directory",
            "offering_count",
        )
        extra_kwargs = dict(
            url={
                "lookup_field": "uuid",
                "view_name": "marketplace-service-provider-account-detail",
            },
        )

    #: Attributes of the person behind the account, keyed by the exposure
    #: setting that governs each.
    USER_ATTRIBUTE_FIELDS = {
        "username": "user_username",
        "full_name": "user_full_name",
        "email": "user_email",
    }

    def _exposed_attributes(self, account) -> set:
        """What every offering the account backs exposes to the provider.

        The account is shared, so an attribute one of its offerings keeps from
        the provider is kept here too. An account backing no offering exposes
        nothing. Resolved once per offering per request.
        """
        cache = self.context.setdefault("_offering_exposure", {})
        exposed = None
        for offering_user in account.offering_users.all():
            offering = offering_user.offering
            if offering.pk not in cache:
                cache[offering.pk] = set(
                    models.OfferingUserAttributeConfig.get_exposed_fields_for_scope(
                        offering
                    )
                )
            exposed = (
                cache[offering.pk] if exposed is None else exposed & cache[offering.pk]
            )
        return exposed or set()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        exposed = self._exposed_attributes(instance)
        for attribute, field in self.USER_ATTRIBUTE_FIELDS.items():
            if field in data and attribute not in exposed:
                data[field] = None
        return data

    def validate_username(self, username):
        """One name per provider directory.

        The model carries a partial unique constraint on (service_provider,
        username), but DRF only derives a validator from it when every field of
        the constraint is writable here -- and service_provider is deliberately
        read-only. Without this check a duplicate name would reach the database
        and surface as a 500 instead of a 400. Case-insensitive because the
        directories these names land in (LDAP, POSIX) treat them so.
        """
        if not username or self.instance is None:
            return username
        taken = (
            models.ServiceProviderAccount.objects.filter(
                service_provider=self.instance.service_provider,
                username__iexact=username,
            )
            .exclude(pk=self.instance.pk)
            .exists()
        )
        if taken:
            raise serializers.ValidationError(
                _("Another account at this service provider already has this username.")
            )
        return username

    @extend_schema_field(serializers.ChoiceField(choices=OfferingUserStates.VALUES))
    def get_state(self, account) -> str:
        return account.get_state_display()

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_uidnumber(self, account):
        return (account.backend_metadata or {}).get("uidnumber")

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_primarygroup(self, account):
        return (account.backend_metadata or {}).get("primarygroup")

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_login_shell(self, account):
        return (account.backend_metadata or {}).get("loginShell")

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_home_directory(self, account):
        return (account.backend_metadata or {}).get("homeDir")

    @extend_schema_field(serializers.IntegerField())
    def get_offering_count(self, account) -> int:
        """How many of the provider's offerings currently read through this account.

        ServiceProviderAccountViewSet annotates this, so a list page costs one
        query instead of a COUNT per row. The fallback keeps the field correct
        for an instance that did not come from that queryset.
        """
        annotated = getattr(account, "offering_count", None)
        if annotated is not None:
            return annotated
        return account.offering_users.count()


class OfferingUserUpdateRestrictionSerializer(serializers.Serializer):
    is_restricted = serializers.BooleanField(
        help_text="Whether the offering user should be restricted from accessing resources"
    )

    def validate(self, attrs):
        request = self.context["request"]
        offering_user = self.instance
        offering = offering_user.offering
        if not has_permission_on_any_source(
            request,
            PermissionEnum.UPDATE_OFFERING_USER,
            offering,
            ["*", "customer"],
            binding_on_path=True,
        ):
            raise rf_exceptions.PermissionDenied()
        return attrs


class OfferingUserUpdateRuntimeStateSerializer(serializers.Serializer):
    runtime_state = serializers.ChoiceField(
        choices=OfferingUserRuntimeStates.VALUES,
        help_text="Operational/access state of the user account.",
    )
    service_provider_comment = core_serializers.HTMLCleanField(
        required=False,
        allow_blank=True,
        help_text="Optional comment explaining the runtime state change.",
    )
    service_provider_comment_url = serializers.URLField(
        required=False,
        allow_blank=True,
        help_text="Optional URL with additional information for the user.",
    )

    def validate(self, attrs):
        request = self.context["request"]
        offering_user = self.instance
        offering = offering_user.offering
        if not has_permission_on_any_source(
            request,
            PermissionEnum.UPDATE_OFFERING_USER,
            offering,
            ["*", "customer"],
            binding_on_path=True,
        ):
            raise rf_exceptions.PermissionDenied()
        if offering_user.state == OfferingUserStates.DELETED:
            raise serializers.ValidationError(
                "Cannot update runtime state for a deleted offering user."
            )
        return attrs


class OfferingUserStateTransitionSerializer(serializers.Serializer):
    comment = core_serializers.HTMLCleanField(
        required=False,
        allow_blank=True,
        help_text="Comment explaining the state transition",
    )
    comment_url = serializers.URLField(
        required=False,
        allow_blank=True,
        help_text="URL reference related to the state transition comment",
    )

    def validate(self, attrs):
        request = self.context["request"]
        offering_user = self.instance
        offering = offering_user.offering

        if not has_permission_on_any_source(
            request,
            PermissionEnum.UPDATE_OFFERING_USER,
            offering,
            ["*", "customer"],
            binding_on_path=True,
        ):
            raise rf_exceptions.PermissionDenied()

        return attrs


class OfferingUserInitialPasswordSerializer(serializers.Serializer):
    """The password the site agent created the user's backend account with."""

    password = serializers.CharField(
        max_length=255,
        trim_whitespace=False,
        help_text=_(
            "The initial password of the user's account at the backend. It stops "
            "working once the user changes it there."
        ),
    )


class OfferingUserSetInitialPasswordSerializer(OfferingUserInitialPasswordSerializer):
    """The agent's request to store an initial password."""

    username = serializers.CharField(
        required=False,
        # Compared exactly with the stored username; trimming would turn a
        # username with surrounding whitespace into a 409 on every pass.
        trim_whitespace=False,
        help_text=_(
            "The offering user's username the password was created for. When "
            "given, the password is refused if the offering user no longer has "
            "it, so a password for a replaced account is never stored."
        ),
    )


class OfferingUserServiceProviderCommentSerializer(serializers.ModelSerializer):
    """Serializer for service providers to update comment fields."""

    service_provider_comment = core_serializers.HTMLCleanField(
        required=False, allow_blank=True
    )

    class Meta:
        model = models.OfferingUser
        fields = ("service_provider_comment", "service_provider_comment_url")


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


class ResourceProjectSerializer(serializers.ModelSerializer):
    resource = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Resource.objects.all(),
    )
    resource_uuid = serializers.UUIDField(read_only=True, source="resource.uuid")
    resource_name = serializers.ReadOnlyField(source="resource.name")
    state = serializers.CharField(source="get_state_display", read_only=True)
    # default=None is required: without it DRF raises SkipField when
    # removed_by is NULL and drops the key from the payload entirely, while
    # the OpenAPI schema still declares it required — generated SDK clients
    # then crash with KeyError on every project that has not been removed.
    # allow_null keeps the declared type in sync with that null value.
    removed_by_username = serializers.CharField(
        source="removed_by.username", read_only=True, allow_null=True, default=None
    )
    created_by_username = serializers.CharField(
        source="created_by.username", read_only=True, allow_null=True, default=None
    )
    # The model field is nullable; without allow_null the OpenAPI schema
    # declares it non-nullable and generated SDK clients call from_dict(None).
    termination_metadata = serializers.JSONField(read_only=True, allow_null=True)

    class Meta:
        model = models.ResourceProject
        fields = (
            "uuid",
            "resource",
            "name",
            "description",
            "backend_id",
            "state",
            "error_message",
            "limits",
            "current_usages",
            "resource_uuid",
            "resource_name",
            "created",
            "modified",
            "is_removed",
            "removed_date",
            "removed_by",
            "removed_by_username",
            "created_by_username",
            "termination_metadata",
        )
        read_only_fields = (
            "uuid",
            "backend_id",
            "state",
            "error_message",
            "current_usages",
            "created",
            "modified",
            "is_removed",
            "removed_date",
            "removed_by",
            "removed_by_username",
            "created_by_username",
            "termination_metadata",
        )
        # Disable DRF auto-validators. The model has a partial UniqueConstraint
        # (Q(is_removed=False)) that DRF tries to validate with is_removed read
        # from attrs, but is_removed is read-only here so the auto-validator
        # crashes with KeyError on PATCH. We re-implement the check explicitly
        # below in validate() so create/update still get a clean 400.
        validators: list = []

    def validate(self, attrs):
        # Resolve the resource: provided on create, taken from the instance on update.
        resource = attrs.get("resource") or (
            self.instance.resource if self.instance else None
        )
        if resource is None:
            return attrs
        offering = resource.offering
        plugin_options = offering.plugin_options or {}
        if not plugin_options.get("enable_resource_projects"):
            raise ValidationError(
                "Resource projects are not enabled for this offering."
            )

        # Active-name uniqueness: the model has a partial UniqueConstraint
        # over is_removed=False, but DRF's auto-validator can't be used
        # (see Meta.validators above), so check explicitly here.
        name = attrs.get("name")
        if name:
            sibling_qs = models.ResourceProject.available_objects.filter(
                resource=resource, name=name
            )
            if self.instance is not None:
                sibling_qs = sibling_qs.exclude(pk=self.instance.pk)
            if sibling_qs.exists():
                raise rf_exceptions.ValidationError(
                    {
                        "name": _(
                            "A resource project with this name already exists "
                            "on this resource."
                        )
                    }
                )

        # When the offering requires limits, every limit-billing component
        # must have a value. Enforced on create, and on update only when
        # the user actually touches `limits` (otherwise a partial update
        # that doesn't change limits would spuriously trip this check).
        # Use case: backends that reject projects without quotas, e.g. the
        # rancher-keycloak-operator's project-level resourceQuota.limit.
        is_create = self.instance is None
        if plugin_options.get("resource_projects_limits_required") and (
            is_create or "limits" in attrs
        ):
            # Mirror utils.get_components_map: any component that's
            # sub-allocatable to a project is also required when this
            # flag is on. That's LIMIT-billed plus prepaid ONE_TIME
            # (e.g. helpdesk-style up-front allocations).
            required_types = sorted(offering.get_limit_components(resource.plan))
            provided = attrs.get("limits") or {}
            missing = [t for t in required_types if not provided.get(t)]
            if missing:
                raise rf_exceptions.ValidationError(
                    {
                        "limits": (
                            "This offering requires limits for all "
                            f"components. Missing or empty: {missing}."
                        )
                    }
                )

        # Limits validation. On partial updates `limits` may be omitted —
        # in that case we skip enforcement (no change requested).
        limits = attrs.get("limits")
        if limits is None:
            return attrs

        # Per-component bounds (offering component min/max) apply regardless
        # of the policy: an operator's component caps are always honoured.
        for component, value in utils.get_components_map(
            limits, offering, resource.plan
        ):
            utils.validate_min_max_limit(value, component)

        policy = plugin_options.get("resource_projects_limit_policy", "none")
        if policy not in ("none", "per_project", "aggregate"):
            raise ValidationError(
                {
                    "limits": (
                        f"Unknown resource_projects_limit_policy: '{policy}'. "
                        "Allowed values: 'none', 'per_project', 'aggregate'."
                    )
                }
            )
        if policy == "none":
            return attrs

        resource_limits = resource.limits or {}

        if policy == "per_project":
            errors = {}
            for key, value in limits.items():
                cap = resource_limits.get(key)
                if cap is not None and value > cap:
                    errors[key] = (
                        f"Project limit {value} exceeds the parent resource limit {cap}."
                    )
            if errors:
                raise rf_exceptions.ValidationError({"limits": errors})

        elif policy == "aggregate":
            sibling_qs = models.ResourceProject.available_objects.filter(
                resource=resource
            )
            if self.instance is not None:
                sibling_qs = sibling_qs.exclude(pk=self.instance.pk)
            sibling_totals: dict[str, int] = {}
            for sibling in sibling_qs.only("limits"):
                for key, value in (sibling.limits or {}).items():
                    sibling_totals[key] = sibling_totals.get(key, 0) + value
            errors = {}
            for key, value in limits.items():
                cap = resource_limits.get(key)
                if cap is None:
                    continue
                projected_total = sibling_totals.get(key, 0) + value
                if projected_total > cap:
                    errors[key] = (
                        f"Aggregate project limits ({projected_total}) would exceed "
                        f"the parent resource limit ({cap})."
                    )
            if errors:
                raise rf_exceptions.ValidationError({"limits": errors})

        return attrs

    def create(self, validated_data):
        instance = super().create(validated_data)
        plugin_options = instance.resource.offering.plugin_options or {}
        if plugin_options.get("auto_ok_resource_projects"):
            try:
                instance.set_state_ok()
                instance.save(update_fields=["state"])
            except TransitionNotAllowed:
                # Defensive: a fresh CREATING row should always be eligible.
                logger.warning(
                    "auto_ok_resource_projects is enabled but transition to OK "
                    "failed for ResourceProject %s (state=%s).",
                    instance.uuid,
                    instance.get_state_display(),
                )
        return instance


class ResourceProjectBackendIdSerializer(serializers.Serializer):
    backend_id = serializers.CharField()


class ResourceProjectRecoverySerializer(serializers.Serializer):
    restore_team_members = serializers.BooleanField(
        default=False,
        help_text=_(
            "Recreate the UserRole rows captured at soft-delete time. "
            "Requires termination_metadata to be present (set on soft-deletes "
            "performed after the recovery feature shipped)."
        ),
    )
    send_invitations_to_previous_members = serializers.BooleanField(
        default=False,
        help_text=_(
            "Send invitations to users who had access before soft-delete. "
            "Mutually exclusive with restore_team_members."
        ),
    )

    def validate(self, attrs):
        if attrs.get("restore_team_members") and attrs.get(
            "send_invitations_to_previous_members"
        ):
            raise serializers.ValidationError(
                "restore_team_members and send_invitations_to_previous_members "
                "are mutually exclusive."
            )
        return attrs


class ResourceProjectErrorMessageSerializer(serializers.Serializer):
    """Body for ``ResourceProjectViewSet.set_state_erred``.

    Mirrors how site agents (e.g. waldur-site-agent's rancher-kc-crd
    plugin) report a downstream-operator failure back to Waldur. The
    field is optional so callers that just want to flip the FSM
    without an explanation can post an empty body.
    """

    error_message = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="Free-form description of why the project transitioned to Erred.",
    )


class MemberSyncFieldsMixin(serializers.Serializer):
    """Adds agent-reported sync fields to a UserRole-shaped serializer.

    The fields are emitted only when the view put a ``member_sync_index``
    into the context (i.e. the offering opted in via
    ``enable_membership_sync_status`` and the view prefetched the rows).
    Otherwise they are dropped from the payload entirely, so opted-out
    offerings keep today's exact response shape. An index hit of None
    serializes as null — "the agent has not reported on this grant",
    which is distinct from any real state.
    """

    sync_state = serializers.SerializerMethodField()
    sync_message = serializers.SerializerMethodField()
    sync_reported_at = serializers.SerializerMethodField()

    def _sync_row(self, user_role):
        index = self.context.get("member_sync_index")
        if index is None:
            return None
        scope = user_role.scope
        if isinstance(scope, models.ResourceProject):
            key = (user_role.user_id, "resource_project", scope.id, user_role.role.name)
        else:
            key = (user_role.user_id, "resource", None, user_role.role.name)
        return index.get(key)

    def get_sync_state(self, user_role) -> str | None:
        row = self._sync_row(user_role)
        return row and row.state

    def get_sync_message(self, user_role) -> str | None:
        row = self._sync_row(user_role)
        return row and row.message

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_sync_reported_at(self, user_role):
        row = self._sync_row(user_role)
        if row is None:
            return None
        # A report leaves unchanged rows untouched, so when the agent last
        # reported lives on the resource. Rows stored before that record
        # existed fall back to their own timestamp.
        return self.context.get("member_sync_reported_at") or row.modified

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.context.get("member_sync_index") is None:
            for field in ("sync_state", "sync_message", "sync_reported_at"):
                data.pop(field, None)
        return data


class NestedResourceProjectPermissionSerializer(
    MemberSyncFieldsMixin, serializers.ModelSerializer
):
    """Mirrors NestedProjectPermissionSerializer from waldur_core.structure
    but for ResourceProject scope. Used inside ResourceTeamMemberSerializer
    to expose a user's per-resource_project role grants under one Resource."""

    url = serializers.HyperlinkedRelatedField(
        source="scope",
        lookup_field="uuid",
        view_name="marketplace-resource-project-detail",
        read_only=True,
    )
    uuid = serializers.CharField(read_only=True, source="scope.uuid")
    name = serializers.CharField(read_only=True, source="scope.name")
    role_name = serializers.CharField(read_only=True, source="role.name")
    role_uuid = serializers.UUIDField(read_only=True, source="role.uuid")

    class Meta:
        model = permission_models.UserRole
        fields = [
            "url",
            "uuid",
            "name",
            "role_name",
            "role_uuid",
            "expiration_time",
            "sync_state",
            "sync_message",
            "sync_reported_at",
        ]


class NestedResourceRolePermissionSerializer(
    MemberSyncFieldsMixin, serializers.ModelSerializer
):
    """A single resource-scope role grant. Used inside
    ResourceTeamMemberSerializer.roles so users holding several
    resource-scope roles expose all of them, not just one."""

    role_name = serializers.CharField(read_only=True, source="role.name")
    role_uuid = serializers.UUIDField(read_only=True, source="role.uuid")

    class Meta:
        model = permission_models.UserRole
        fields = [
            "role_name",
            "role_uuid",
            "expiration_time",
            "sync_state",
            "sync_message",
            "sync_reported_at",
        ]


class MemberSyncStatusEntrySerializer(serializers.Serializer):
    """One reported grant in a set_membership_sync_statuses payload."""

    username = serializers.CharField(required=False, allow_blank=True)
    user_uuid = serializers.UUIDField(required=False)
    scope_type = serializers.ChoiceField(
        choices=models.ResourceMemberSyncStatus.ScopeTypes.CHOICES
    )
    resource_project_uuid = serializers.UUIDField(required=False)
    # Bounded by the column: a longer name used to reach the INSERT and fail
    # there with a DataError (HTTP 500) instead of a 400.
    role_name = serializers.CharField(
        max_length=models.ResourceMemberSyncStatus._meta.get_field(
            "role_name"
        ).max_length
    )
    state = serializers.ChoiceField(
        choices=models.ResourceMemberSyncStatus.States.CHOICES
    )
    message = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        if not attrs.get("username") and not attrs.get("user_uuid"):
            raise rf_exceptions.ValidationError(
                "Either username or user_uuid is required."
            )
        if (
            attrs["scope_type"]
            == models.ResourceMemberSyncStatus.ScopeTypes.RESOURCE_PROJECT
            and not attrs.get("resource_project_uuid")
        ):
            raise rf_exceptions.ValidationError(
                "resource_project_uuid is required for resource_project scope."
            )
        return attrs


class MemberSyncStatusReportSerializer(serializers.Serializer):
    """Full-replace report of a resource's member sync statuses."""

    statuses = MemberSyncStatusEntrySerializer(many=True)


class MemberSyncStatusReportResultSerializer(serializers.Serializer):
    """Result of a sync-status report: how many rows landed, what was skipped."""

    stored = serializers.IntegerField()
    skipped = serializers.ListField(child=serializers.CharField())


class ResourceTeamMemberSerializer(
    core_serializers.RestrictedSerializerMixin, serializers.ModelSerializer
):
    """One row per user with their direct Resource roles plus a nested
    list of their per-ResourceProject grants under THIS resource. Mirrors
    structure.serializers.CustomerUserSerializer.

    ``roles`` carries every resource-scope grant; the scalar
    ``role_name``/``role_uuid``/``expiration_time`` reflect the first
    grant only and are kept for backward compatibility.
    """

    expiration_time = serializers.SerializerMethodField()
    resource_projects = serializers.SerializerMethodField()
    role_name = serializers.SerializerMethodField()
    role_uuid = serializers.SerializerMethodField()
    roles = serializers.SerializerMethodField()

    class Meta:
        model = core_models.User
        fields = [
            "url",
            "uuid",
            "username",
            "full_name",
            "email",
            "image",
            "role_name",
            "role_uuid",
            "roles",
            "expiration_time",
            "resource_projects",
        ]
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
        }

    def _get_resource_permissions(self, user):
        # Prefer the per-user grants the view bulk-loaded into context; fall
        # back to a per-user query for callers that did not prefetch.
        by_user = self.context.get("resource_roles_by_user")
        if by_user is not None:
            return by_user.get(user.id, [])
        resource = self.context["resource"]
        return list(
            permission_models.UserRole.objects.filter(
                content_type=ContentType.objects.get_for_model(models.Resource),
                object_id=resource.id,
                user=user,
                is_active=True,
            )
            .select_related("role")
            .order_by("role__name")
        )

    def _get_resource_permission(self, user):
        permissions = self._get_resource_permissions(user)
        return permissions[0] if permissions else None

    def get_role_name(self, user) -> str | None:
        permission = self._get_resource_permission(user)
        return permission and permission.role.name

    def get_role_uuid(self, user) -> str | None:
        permission = self._get_resource_permission(user)
        return permission and permission.role.uuid.hex

    @extend_schema_field(NestedResourceRolePermissionSerializer(many=True))
    def get_roles(self, user):
        return NestedResourceRolePermissionSerializer(
            self._get_resource_permissions(user), many=True, context=self.context
        ).data

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_expiration_time(self, user):
        permission = self._get_resource_permission(user)
        return permission and permission.expiration_time

    @extend_schema_field(NestedResourceProjectPermissionSerializer(many=True))
    def get_resource_projects(self, user):
        # Prefer the per-user grants the view bulk-loaded (with their
        # generic-FK scope primed); fall back to a per-user query otherwise.
        by_user = self.context.get("rp_roles_by_user")
        if by_user is not None:
            grants = by_user.get(user.id, [])
        else:
            resource = self.context["resource"]
            rp_ids = models.ResourceProject.available_objects.filter(
                resource=resource
            ).values_list("id", flat=True)
            grants = permission_models.UserRole.objects.filter(
                content_type=ContentType.objects.get_for_model(models.ResourceProject),
                object_id__in=rp_ids,
                user=user,
                is_active=True,
            ).select_related("role")
        return NestedResourceProjectPermissionSerializer(
            grants, many=True, context=self.context
        ).data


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


class ResourceTerminateSerializer(serializers.Serializer):
    attributes = serializers.JSONField(
        label=_("Termination attributes"),
        required=False,
        help_text="Optional attributes/parameters to pass to the termination operation",
    )


class ResourceSetStateErredSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Resource
        fields = ("error_message", "error_traceback")
        extra_kwargs = dict(
            error_message={"required": False},
            error_traceback={"required": False},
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


class ResourceSetLimitsSerializer(serializers.Serializer):
    limits = serializers.JSONField(
        help_text="Dictionary mapping component types to their new limit values"
    )

    class Meta:
        model = models.Resource
        fields = ("limits",)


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


core_signals.pre_serializer_fields.connect(
    sender=structure_serializers.ProjectSerializer,
    receiver=add_marketplace_resource_count,
)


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


class OrganizationGroupsSerializer(serializers.Serializer):
    organization_groups = serializers.HyperlinkedRelatedField(
        queryset=structure_models.OrganizationGroup.objects.all(),
        view_name="organization-group-detail",
        lookup_field="uuid",
        required=False,
        many=True,
    )

    def save(self, **kwargs):
        if isinstance(self.instance, models.Offering):
            offering = self.instance
            organization_groups = self.validated_data["organization_groups"]
            offering.organization_groups.clear()

            if organization_groups:
                offering.organization_groups.add(*organization_groups)
        elif isinstance(self.instance, models.Plan):
            plan = self.instance
            organization_groups = self.validated_data["organization_groups"]
            plan.organization_groups.clear()

            if organization_groups:
                plan.organization_groups.add(*organization_groups)

        elif isinstance(self.instance, structure_models.Customer):
            customer = self.instance
            organization_groups = self.validated_data["organization_groups"]
            customer.organization_groups.clear()

            if organization_groups:
                customer.organization_groups.add(*organization_groups)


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


class ComponentUsagesStatsSerializer(serializers.Serializer):
    usage = serializers.DecimalField(
        decimal_places=2, max_digits=20, help_text="Total usage amount"
    )
    offering_uuid = serializers.UUIDField(
        source="resource__offering__uuid", help_text="UUID of the offering"
    )
    component_type = serializers.CharField(
        source="component__type", help_text="Type of the component"
    )
    offering_country = serializers.CharField(
        read_only=True, help_text="Country of the offering"
    )
    organization_group_name = serializers.CharField(
        read_only=True, help_text="Name of the organization group"
    )
    organization_group_uuid = serializers.CharField(
        read_only=True, help_text="UUID of the organization group"
    )


class ComponentUsagesPerMonthStatsSerializer(ComponentUsagesStatsSerializer):
    month = serializers.IntegerField(
        source="billing_period__month", help_text="Month of the billing period"
    )
    year = serializers.IntegerField(
        source="billing_period__year", help_text="Year of the billing period"
    )


class ComponentUsagesPerProjectSerializer(serializers.Serializer):
    project_uuid = serializers.UUIDField(help_text="UUID of the project")
    component_type = serializers.CharField(help_text="Type of the component")
    usage = serializers.IntegerField(
        read_only=True, help_text="Total usage for the component"
    )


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


class BaseNestedUsagesSerializer(serializers.Serializer):
    usages = serializers.DictField(
        child=serializers.DictField(
            child=serializers.DecimalField(decimal_places=2, max_digits=20),
        ),
        help_text="Nested dictionary of usage values by category and component type",
    )


class BaseNestedLimitsSerializer(serializers.Serializer):
    limits = serializers.DictField(
        child=serializers.DictField(
            child=serializers.DecimalField(decimal_places=2, max_digits=20),
        ),
        help_text="Nested dictionary of resource limits by category and component type",
    )


class ProjectsUsagesGroupedByOecdSerializer(BaseNestedUsagesSerializer):
    pass


class ProjectsUsagesGroupedByIndustryFlagSerializer(BaseNestedUsagesSerializer):
    pass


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


class ResourcesLimitsSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the offering"
    )
    name = serializers.CharField(read_only=True, help_text="Name of the limit")
    value = serializers.IntegerField(read_only=True, help_text="Limit value")
    offering_country = serializers.CharField(
        read_only=True, help_text="Country of the offering"
    )
    organization_group_name = serializers.CharField(
        read_only=True, help_text="Name of the organization group"
    )
    organization_group_uuid = serializers.CharField(
        read_only=True, help_text="UUID of the organization group"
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
        return utils.get_service_provider_resources(service_provider).filter(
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
        projects = utils.get_service_provider_project_ids(service_provider)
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
            "payment_profiles",
            "projects_count",
            "users_count",
            "projects",
            "users",
        )

    payment_profiles = serializers.SerializerMethodField()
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

    @extend_schema_field(PaymentProfileSerializer(many=True))
    def get_payment_profiles(self, customer):
        return get_payment_profiles(self, customer)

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


class FingerprintSerializer(serializers.Serializer):
    md5 = serializers.CharField(read_only=True, help_text="MD5 fingerprint of SSH key")
    sha256 = serializers.CharField(
        read_only=True, help_text="SHA256 fingerprint of SSH key"
    )
    sha512 = serializers.CharField(
        read_only=True, help_text="SHA512 fingerprint of SSH key"
    )


class BaseServiceAccountSerializer(
    serializers.HyperlinkedModelSerializer, core_serializers.AugmentedSerializerMixin
):
    error_message = serializers.CharField(read_only=True)
    state = serializers.SerializerMethodField()

    class Meta:
        model = models.BaseServiceAccount
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "username",
            "description",
            "error_message",
            "error_traceback",
            "state",
        )
        read_only_fields = [
            "backend_id",
            "error_message",
            "error_traceback",
        ]

    @extend_schema_field(serializers.ChoiceField(choices=ServiceAccountState.VALUES))
    def get_state(
        self, service_account: models.BaseServiceAccount
    ) -> ServiceAccountStatesType:
        return service_account.get_state_display()


class BaseScopedServiceAccountSerializer(BaseServiceAccountSerializer):
    token = serializers.SerializerMethodField()
    expires_at = serializers.SerializerMethodField()

    class Meta:
        model = models.ScopedServiceAccount
        fields = BaseServiceAccountSerializer.Meta.fields + (
            "token",
            "email",
            "expires_at",
            "preferred_identifier",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-service-account-detail",
            },
        }
        # The backend assigns the username on create, and every later backend
        # call addresses the account by it, with a token valid for every
        # tenant. Writable, it let a manager point their own account at
        # another tenant's and close that one.
        read_only_fields = BaseServiceAccountSerializer.Meta.read_only_fields + [
            "username"
        ]

    # Set on create, fixed afterwards. Not AugmentedSerializerMixin's
    # protected_fields: ModelSerializer comes before the mixin in this class's
    # MRO and its get_fields() doesn't call super(), so they would do nothing.
    # Writable, the scope let a manager move their own account into another
    # tenant's project or customer, or out of every scope with null.
    fields_fixed_after_create = ("project", "customer", "preferred_identifier")

    def get_fields(self):
        fields = super().get_fields()
        if self.instance is not None:
            for name in self.fields_fixed_after_create:
                if name in fields:
                    fields[name].read_only = True
        return fields

    def validate_preferred_identifier(self, value):
        # The backend may name the account after it, and a name outside the
        # allowlist would leave an account Waldur can neither store nor close.
        if value:
            try:
                utils.validate_account_username(value)
            except utils.InvalidAccountUsername:
                raise serializers.ValidationError(
                    _(
                        "Use only letters, digits, '.', '_' and '-', "
                        "and not '.' or '..' alone."
                    )
                )
        return value

    def get_token(self, obj) -> str | None:
        if hasattr(obj, "_token"):
            return obj._token
        return None

    def get_expires_at(self, obj) -> str | None:
        if hasattr(obj, "_expires_at"):
            return obj._expires_at
        return None


class ProjectServiceAccountSerializer(BaseScopedServiceAccountSerializer):
    project = serializers.SlugRelatedField(
        queryset=structure_models.Project.available_objects.all(),
        slug_field="uuid",
        allow_null=True,
    )
    project_uuid = serializers.UUIDField(read_only=True, source="project.uuid")
    project_name = serializers.CharField(read_only=True, source="project.name")

    customer_uuid = serializers.UUIDField(
        read_only=True, source="project.customer.uuid"
    )
    customer_name = serializers.CharField(
        read_only=True, source="project.customer.name"
    )
    customer_abbreviation = serializers.CharField(
        read_only=True, source="project.customer.abbreviation"
    )

    class Meta(BaseScopedServiceAccountSerializer.Meta):
        model = models.ProjectServiceAccount
        fields = BaseScopedServiceAccountSerializer.Meta.fields + (
            "project",
            "project_uuid",
            "project_name",
            "customer_uuid",
            "customer_name",
            "customer_abbreviation",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-project-service-account-detail",
            },
        }


class CustomerServiceAccountSerializer(BaseScopedServiceAccountSerializer):
    customer = serializers.SlugRelatedField(
        queryset=structure_models.Customer.objects.all(),
        slug_field="uuid",
        allow_null=True,
    )
    customer_uuid = serializers.UUIDField(read_only=True, source="customer.uuid")
    customer_name = serializers.CharField(read_only=True, source="customer.name")

    class Meta(BaseScopedServiceAccountSerializer.Meta):
        model = models.CustomerServiceAccount
        fields = BaseScopedServiceAccountSerializer.Meta.fields + (
            "customer",
            "customer_uuid",
            "customer_name",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-customer-service-account-detail",
            },
        }


# Who RobotAccountSerializer.validate lets create and change a robot account:
# the permission held on the organization of the resource's offering. Change
# them together.
CREATES_ROBOT_ACCOUNT = access.permission(
    PermissionEnum.CREATE_RESOURCE_ROBOT_ACCOUNT, ["resource.offering.customer"]
)
UPDATES_ROBOT_ACCOUNT = access.permission(
    PermissionEnum.UPDATE_RESOURCE_ROBOT_ACCOUNT, ["resource.offering.customer"]
)


class RobotAccountSerializer(BaseServiceAccountSerializer):
    keys = serializers.ListField(child=serializers.CharField(), required=False)
    url = serializers.HyperlinkedIdentityField(
        view_name="marketplace-robot-account-detail", lookup_field="uuid"
    )
    state = serializers.SerializerMethodField()

    @extend_schema_field(serializers.ChoiceField(choices=RobotAccountStates.VALUES))
    def get_state(
        self, robot_account: models.RobotAccount
    ) -> Literal[
        "Requested",
        "Creating",
        "OK",
        "Requested deletion",
        "Deleted",
        "Error",
    ]:
        return robot_account.get_state_display()

    class Meta:
        model = models.RobotAccount
        fields = BaseServiceAccountSerializer.Meta.fields + (
            "resource",
            "type",
            "users",
            "keys",
            "backend_id",
            "fingerprints",
            "responsible_user",
            "state",
        )

        protected_fields = ["resource"]
        read_only_fields = BaseServiceAccountSerializer.Meta.read_only_fields + [
            "state",
        ]
        extra_kwargs = dict(
            resource={
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-detail",
            },
            users={"lookup_field": "uuid", "view_name": "user-detail"},
            responsible_user={
                "lookup_field": "uuid",
                "view_name": "user-detail",
                "allow_null": True,
            },
        )

    fingerprints = serializers.SerializerMethodField()

    @extend_schema_field(FingerprintSerializer(many=True))
    def get_fingerprints(self, robot_account):
        fingerprints = []
        for key in robot_account.keys:
            md5_fp, sha256fp, sha512_fp = get_ssh_key_fingerprints(key)
            fingerprints.append(
                {
                    "md5": md5_fp,
                    "sha256": sha256fp,
                    "sha512": sha512_fp,
                }
            )
        return fingerprints

    def validate_keys(self, keys):
        if not isinstance(keys, list):
            raise serializers.ValidationError(
                "JSON list of SSH public keys is expected."
            )
        for key in keys:
            validate_ssh_public_key(key)
        return keys

    def validate(self, validated_data):
        if self.instance:
            resource = self.instance.resource
        else:
            resource = validated_data["resource"]

        request = self.context["request"]
        if self.instance:
            permission = PermissionEnum.UPDATE_RESOURCE_ROBOT_ACCOUNT
        else:
            permission = PermissionEnum.CREATE_RESOURCE_ROBOT_ACCOUNT

        if not has_permission(request, permission, resource.offering.customer):
            raise PermissionDenied()

        if "users" in validated_data:
            users = validated_data["users"]
        elif self.instance:
            users = self.instance.users.all()
        else:
            users = []

        resource_users = utils.get_resource_users(resource)
        missing_users = set(user.id for user in users) - set(
            user.id for user in resource_users
        )
        if missing_users:
            invalid_user_objects = [user for user in users if user.id in missing_users]
            user_details = []
            for user in invalid_user_objects:
                identifier = user.full_name or user.email
                user_details.append(str(identifier))
            raise serializers.ValidationError(
                f"Users {', '.join(user_details)} should belong to the same project or organization as the resource."
            )

        responsible_user = validated_data.get("responsible_user")
        if responsible_user and responsible_user not in resource_users:
            identifier = responsible_user.full_name or responsible_user.email
            raise serializers.ValidationError(
                f"The responsible user {identifier} should belong to the same project or organization as the resource."
            )
        # Only people this request newly links need consent, for every caller
        # including staff. Re-sending links that already exist is allowed, so
        # an edit still succeeds when a linked user has since revoked consent.
        # Reads hide that user from the service provider, and a provider save
        # of that redacted payload does not detach them.
        if utils.offering_consent_is_enforced(resource.offering) and (
            "users" in validated_data or "responsible_user" in validated_data
        ):
            offering = resource.offering
            existing_users = list(self.instance.users.all()) if self.instance else []
            existing_ids = {user.id for user in existing_users}
            current_responsible_id = (
                self.instance.responsible_user_id if self.instance else None
            )
            people = list(existing_users)
            if "users" in validated_data:
                people.extend(validated_data["users"])
            if responsible_user:
                people.append(responsible_user)
            if current_responsible_id:
                people.append(self.instance.responsible_user)
            consented_ids = utils.active_offering_consent_user_ids(people, offering)
            if "users" in validated_data:
                missing_consent = [
                    user
                    for user in validated_data["users"]
                    if user is not None
                    and user.id not in existing_ids
                    and user.id not in consented_ids
                ]
                if missing_consent:
                    names = ", ".join(
                        user.full_name or user.email for user in missing_consent
                    )
                    raise serializers.ValidationError(
                        f"Users {names} have not accepted the Terms of Service for this offering."
                    )
            if (
                "responsible_user" in validated_data
                and responsible_user
                and responsible_user.id != current_responsible_id
                and responsible_user.id not in consented_ids
            ):
                identifier = responsible_user.full_name or responsible_user.email
                raise serializers.ValidationError(
                    f"The responsible user {identifier} has not accepted the Terms of Service for this offering."
                )
            utils.retain_robot_account_users_hidden_from_caller(
                self.instance,
                validated_data,
                request.user,
                consented_ids,
            )
        return validated_data

    def to_representation(self, instance):
        data = super().to_representation(instance)
        consented_uuids = self._consented_uuids_for_provider(instance)
        if consented_uuids is None:
            return data

        if "users" in data:
            data["users"] = [
                row
                for row in data["users"]
                if self._row_user_uuid(row) in consented_uuids
            ]
        responsible = data.get("responsible_user")
        if responsible and self._row_user_uuid(responsible) not in consented_uuids:
            data["responsible_user"] = None
        if "user_keys" in data:
            data["user_keys"] = [
                row
                for row in data["user_keys"]
                if row.get("user_uuid") in consented_uuids
            ]
        return data

    @staticmethod
    def _row_user_uuid(row):
        # Details rows are nested users; the write serializer renders hyperlinks.
        if isinstance(row, dict):
            return row.get("uuid")
        return uuid_lib.UUID(resolve(core_utils.clear_url(row)).kwargs["uuid"]).hex

    def _consented_uuids_for_provider(self, instance):
        """Uuids to keep, or None when this caller sees every linked user.

        The provider gate and the consent lookup are cached on the serializer
        context once per offering for the whole response, so a list does not
        repeat them per row. Only the consumer-side check runs per account.
        """
        cache = self.context.setdefault("_robot_account_consent_redaction", {})
        resource = instance.resource
        offering = resource.offering
        if offering.pk not in cache:
            cache[offering.pk] = self._load_consented_uuids(offering, cache)
        consented_uuids = cache[offering.pk]
        if consented_uuids is None:
            return None
        if utils.is_on_consuming_side(resource, cache["scopes"]):
            return None
        return consented_uuids

    def _load_consented_uuids(self, offering, cache):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return None
        if "scopes" not in cache:
            cache["scopes"] = utils.robot_account_caller_scopes(user)
        if not utils.is_provider_gated_for_offering(user, offering, cache["scopes"]):
            return None
        people = []
        for account in self._accounts_sharing_offering(offering):
            people.extend(account.users.all())
            if account.responsible_user_id:
                people.append(account.responsible_user)
        return {
            person.uuid.hex
            for person in utils.users_with_active_offering_consent(people, offering)
        }

    def _accounts_sharing_offering(self, offering):
        # In a list the parent ListSerializer holds the page being rendered.
        parent = self.parent
        accounts = None
        if (
            parent is not None
            and getattr(parent, "many", False)
            and parent.instance is not None
        ):
            accounts = parent.instance
        if accounts is None:
            return [self.instance]
        if isinstance(accounts, QuerySet):
            accounts = list(accounts)
        return [
            account
            for account in accounts
            if account.resource.offering_id == offering.pk
        ]


set_override(
    RobotAccountSerializer,
    "optional_fields",
    ["state", "error_message", "error_traceback"],
)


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


class RobotAccountErrorSerializer(serializers.Serializer):
    error_message = serializers.CharField(
        required=False, help_text=_("Error message to be saved to the robot account")
    )


class RobotAccountDetailsSerializer(
    core_serializers.RestrictedSerializerMixin, RobotAccountSerializer
):
    users = structure_serializers.BasicUserSerializer(many=True, read_only=True)
    responsible_user = structure_serializers.BasicUserSerializer(
        read_only=True, allow_null=True
    )
    user_keys = serializers.SerializerMethodField()
    resource_uuid = serializers.UUIDField(read_only=True, source="resource.uuid")
    resource_name = serializers.CharField(read_only=True, source="resource.name")
    resource_backend_id = serializers.CharField(
        read_only=True, source="resource.backend_id"
    )
    project_uuid = serializers.UUIDField(read_only=True, source="resource.project.uuid")
    project_name = serializers.CharField(read_only=True, source="resource.project.name")
    customer_uuid = serializers.UUIDField(
        read_only=True, source="resource.project.customer.uuid"
    )
    customer_name = serializers.CharField(
        read_only=True, source="resource.project.customer.name"
    )
    provider_uuid = serializers.UUIDField(
        read_only=True, source="resource.offering.customer.uuid"
    )
    provider_name = serializers.CharField(
        read_only=True, source="resource.offering.customer.name"
    )
    offering_plugin_options = MergedPluginOptionsField(
        read_only=True, source="resource.offering.plugin_options"
    )

    class Meta(RobotAccountSerializer.Meta):
        fields = RobotAccountSerializer.Meta.fields + (
            "user_keys",
            "resource_name",
            "resource_uuid",
            "resource_backend_id",
            "project_name",
            "project_uuid",
            "customer_uuid",
            "customer_name",
            "provider_uuid",
            "provider_name",
            "offering_plugin_options",
        )

    @extend_schema_field(structure_serializers.SshKeySerializer(many=True))
    def get_user_keys(self, instance):
        return structure_serializers.SshKeySerializer(
            core_models.SshPublicKey.objects.filter(user__in=instance.users.all()),
            context=self.context,
            many=True,
        ).data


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


class IntegrationStatusSerializer(serializers.ModelSerializer):
    status = serializers.CharField(read_only=True, source="get_status_display")
    agent_type = serializers.SerializerMethodField()

    class Meta:
        model = models.IntegrationStatus
        fields = (
            "agent_type",
            "status",
            "last_request_timestamp",
            "service_name",
        )

    def get_agent_type(
        self, integration_status: models.IntegrationStatus
    ) -> Literal[
        "Order processing",
        "Usage reporting",
        "Glauth sync",
        "Resource sync",
        "Event processing",
        "unknown",
    ]:
        agent_type_map = {k: v for k, v in models.IntegrationStatus.AgentTypes.CHOICES}
        return agent_type_map.get(int(integration_status.agent_type), "unknown")


class IntegrationStatusDetailsSerializer(
    serializers.HyperlinkedModelSerializer, IntegrationStatusSerializer
):
    class Meta:
        model = models.IntegrationStatus
        fields = (
            "agent_type",
            "status",
            "last_request_timestamp",
            "offering",
            "url",
        )
        protected_fields = ("offering",)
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


# Who ComponentUserUsageLimitSerializer.validate lets set a limit: the
# permission held on the project, or its organization, of the resource the
# request names. Change the two together.
CREATES_COMPONENT_USER_USAGE_LIMIT = access.permission(
    PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION,
    ["resource.project", "resource.project.customer"],
)


class ComponentUserUsageLimitSerializer(
    serializers.HyperlinkedModelSerializer, GetValueMixin
):
    component = serializers.SlugRelatedField(
        queryset=models.OfferingComponent.objects.all(),
        slug_field="uuid",
    )
    component_type = serializers.ReadOnlyField(source="component.type")

    class Meta:
        model = models.ComponentUserUsageLimit
        fields = (
            "url",
            "uuid",
            "resource",
            "component",
            "component_type",
            "user",
            "limit",
        )

        protected_fields = ("resource",)

        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "component-user-usage-limit-detail",
            },
            "resource": {
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-detail",
            },
            "user": {
                "lookup_field": "uuid",
                "view_name": "marketplace-offering-user-detail",
            },
        }

    def validate_limit(self, limit):
        if limit < 0:
            raise serializers.ValidationError("Limit must be a positive number.")
        return limit

    def validate(self, attrs):
        component = self.get_from_attrs_or_instance(attrs, "component")
        resource = self.get_from_attrs_or_instance(attrs, "resource")
        offering_user = self.get_from_attrs_or_instance(attrs, "user")

        if not resource.project.has_user(offering_user.user):
            raise serializers.ValidationError(
                {"user": "The specified user is not part of the resource's project."}
            )

        if not self.instance:
            if not has_permission(
                self.context["request"],
                PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION,
                resource.project,
            ) and not has_permission(
                self.context["request"],
                PermissionEnum.RESOURCE_CONSUMPTION_LIMITATION,
                resource.project.customer,
            ):
                raise PermissionDenied()

        if not resource.offering.components.filter(uuid=component.uuid).exists():
            raise serializers.ValidationError({"component": "Component is wrong."})

        return attrs


@extend_schema_field(IntegrationStatusSerializer(many=True, allow_null=True))
def get_integration_status(serializer, offering):
    if not utils.can_update_offering_in_any_scope(
        serializer.context["request"], offering
    ):
        return None

    statuses = models.IntegrationStatus.objects.filter(offering=offering)
    serializer = IntegrationStatusSerializer(instance=statuses, many=True)
    return serializer.data


def add_integration_status(sender, fields, **kwargs):
    """Add an integration status field to the serializer."""
    fields["integration_status"] = serializers.SerializerMethodField()
    setattr(sender, "get_integration_status", get_integration_status)


core_signals.pre_serializer_fields.connect(
    sender=ProviderOfferingDetailsSerializer,
    receiver=add_integration_status,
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


class SwitchBillingModeSerializer(serializers.Serializer):
    billing_mode = serializers.ChoiceField(
        choices=SwitchBillingModes.CHOICES,
        help_text="Switch all builtin components to monthly (LIMIT), prepaid (ONE_TIME + is_prepaid), or usage-based billing.",
    )


class RemoveSoftwareCatalogSerializer(serializers.Serializer):
    offering_catalog_uuid = serializers.UUIDField(
        help_text="UUID of the offering catalog to remove"
    )


class RuntimeStatesFilterSerializer(serializers.Serializer):
    project_uuid = serializers.UUIDField(
        required=False,
        help_text="Filter runtime states by resources within a specific project.",
    )
    category_uuid = serializers.UUIDField(
        required=False,
        help_text="Filter runtime states by resources belonging to a specific category.",
    )
    offering_uuid = serializers.UUIDField(
        required=False,
        help_text="Filter runtime states by resources of a specific offering.",
    )
    customer_uuid = serializers.UUIDField(
        required=False,
        help_text="Filter runtime states by resources within a specific customer.",
    )

    def validate(self, attrs):
        if not any(
            attrs.get(field)
            for field in (
                "project_uuid",
                "category_uuid",
                "offering_uuid",
                "customer_uuid",
            )
        ):
            raise serializers.ValidationError(
                "Provide at least one of project_uuid, category_uuid, "
                "offering_uuid or customer_uuid."
            )
        return attrs


class RuntimeStatesSerializer(serializers.Serializer):
    value = serializers.CharField(
        read_only=True, help_text="Value of the runtime state"
    )
    label = serializers.CharField(
        read_only=True, help_text="Human-readable label for the runtime state"
    )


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


class OrderPeriodUsageSerializer(serializers.Serializer):
    type = serializers.CharField(read_only=True, help_text="Component type")
    usage = serializers.FloatField(
        read_only=True,
        help_text="Usage summed since the resource was created, counting each "
        "billing period with its highest reported usage",
    )


class SubresourceOfferingSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(read_only=True, help_text="UUID of the offering")
    type = serializers.CharField(read_only=True, help_text="Type of the offering")


class ImportableResourceSerializer(serializers.Serializer):
    backend_id = serializers.CharField(help_text="Backend identifier of the resource")
    name = serializers.CharField(help_text="Name of the resource")
    type = serializers.CharField(help_text="Type of the resource")
    description = serializers.CharField(
        allow_blank=True, help_text="Description of the resource"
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
        queryset=models.Offering.objects.all(),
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
        model = models.BackendResource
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
        queryset=models.Plan.objects.all(), slug_field="uuid", required=False
    )


# Using shortened "Request" name due to conflict resulting a `spectacular` error
class BackendResourceReqSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    offering = serializers.SlugRelatedField(
        queryset=models.Offering.objects.all(), slug_field="uuid", required=True
    )
    offering_name = serializers.CharField(read_only=True, source="offering.name")
    offering_url = serializers.HyperlinkedRelatedField(
        source="offering",
        lookup_field="uuid",
        view_name="marketplace-public-offering-detail",
        read_only=True,
    )

    class Meta:
        model = models.BackendResourceRequest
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
        model = models.BackendResourceRequest
        fields = ("error_message", "error_traceback")
        protected_fields = ("error_message", "error_traceback")


class MaintenanceAnnouncementOfferingSerializer(serializers.HyperlinkedModelSerializer):
    impact_level_display = serializers.SerializerMethodField()
    affected_partitions = serializers.ListField(
        child=serializers.CharField(max_length=100),
        required=False,
        help_text="Partitions the maintenance takes down; empty means all. "
        "A site agent with maintenance sync reserves only these for a "
        "partial outage.",
    )
    offering_name = serializers.CharField(read_only=True, source="offering.name")

    def get_impact_level_display(
        self, obj: models.MaintenanceAnnouncement
    ) -> Literal[
        "No impact",
        "Degraded performance",
        "Partial outage",
        "Full outage",
    ]:
        return obj.get_impact_level_display()

    class Meta:
        model = models.MaintenanceAnnouncementOffering
        fields = [
            "url",
            "uuid",
            "maintenance",
            "offering",
            "impact_level",
            "impact_level_display",
            "impact_description",
            "affected_partitions",
            "offering_name",
        ]
        extra_kwargs = {
            "url": {
                "view_name": "maintenance-announcement-offering-detail",
                "lookup_field": "uuid",
            },
            "maintenance": {
                "view_name": "maintenance-announcement-detail",
                "lookup_field": "uuid",
            },
            "offering": {
                "lookup_field": "uuid",
                "view_name": "marketplace-provider-offering-detail",
            },
        }

    def validate_maintenance(self, value):
        user = self.context["request"].user
        if user.is_staff:
            return value
        if not permissions.has_maintenance_announcement_permission(
            self.context["request"], value.service_provider
        ):
            raise PermissionDenied(
                "You do not have permission to manage maintenance announcements "
                "for this service provider."
            )
        return value

    def validate_offering(self, value):
        if not value.shared:
            raise serializers.ValidationError(
                "Only shared offerings can be included in maintenance announcements."
            )
        return value

    def validate_affected_partitions(self, value):
        if not isinstance(value, list) or not all(
            isinstance(name, str) and name.strip() for name in value
        ):
            raise serializers.ValidationError("Must be a list of partition names.")
        return sorted({name.strip() for name in value})


class MaintenanceAnnouncementSerializer(serializers.HyperlinkedModelSerializer):
    affected_offerings = MaintenanceAnnouncementOfferingSerializer(
        source="affected_offerings.all",
        many=True,
        read_only=True,
    )
    service_provider_name = serializers.CharField(
        read_only=True, source="service_provider.customer.name"
    )
    state = serializers.SerializerMethodField()
    overrun_minutes = serializers.SerializerMethodField()
    start_delta_minutes = serializers.SerializerMethodField()
    timing_bucket = serializers.SerializerMethodField()

    def get_state(
        self, obj: models.MaintenanceAnnouncement
    ) -> Literal[
        "Draft",
        "Scheduled",
        "In progress",
        "Completed",
        "Cancelled",
    ]:
        return obj.get_state_display()

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_overrun_minutes(self, obj: models.MaintenanceAnnouncement):
        return obj.overrun_minutes

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_start_delta_minutes(self, obj: models.MaintenanceAnnouncement):
        return obj.start_delta_minutes

    @extend_schema_field(
        serializers.ChoiceField(choices=MaintenanceTimingBucket.CHOICES)
    )
    def get_timing_bucket(self, obj: models.MaintenanceAnnouncement):
        return obj.timing_bucket

    class Meta:
        model = models.MaintenanceAnnouncement
        fields = [
            "url",
            "uuid",
            "name",
            "message",
            "internal_notes",
            "maintenance_type",
            "external_reference_url",
            "state",
            "scheduled_start",
            "scheduled_end",
            "actual_start",
            "actual_end",
            "overrun_minutes",
            "start_delta_minutes",
            "timing_bucket",
            "service_provider",
            "created_by",
            "affected_offerings",
            "service_provider_name",
            "state",
            "backend_id",
        ]
        read_only_fields = (
            "state",
            "actual_start",
            "actual_end",
            "created_by",
            "backend_id",
        )
        extra_kwargs = {
            "service_provider": {
                "lookup_field": "uuid",
                "view_name": "marketplace-service-provider-detail",
            },
            "url": {
                "view_name": "maintenance-announcement-detail",
                "lookup_field": "uuid",
            },
            "created_by": {
                "view_name": "user-detail",
                "lookup_field": "uuid",
                "read_only": True,
            },
        }

    def validate_service_provider(self, value):
        user = self.context["request"].user
        if user.is_staff:
            return value
        if not permissions.has_maintenance_announcement_permission(
            self.context["request"], value
        ):
            raise PermissionDenied(
                "You do not have permission to manage maintenance announcements "
                "for this service provider."
            )
        return value

    def create(self, validated_data):
        request = self.context["request"]
        validated_data["created_by"] = request.user
        return super().create(validated_data)


class PublicMaintenanceAnnouncementSerializer(serializers.HyperlinkedModelSerializer):
    affected_offerings = MaintenanceAnnouncementOfferingSerializer(
        source="affected_offerings.all",
        many=True,
        read_only=True,
    )
    service_provider_name = serializers.CharField(
        read_only=True, source="service_provider.customer.name"
    )
    state = serializers.SerializerMethodField()
    maintenance_type_display = serializers.CharField(
        read_only=True, source="get_maintenance_type_display"
    )

    def get_state(
        self, obj: models.MaintenanceAnnouncement
    ) -> Literal[
        "Scheduled",
        "In progress",
        "Completed",
    ]:
        return obj.get_state_display()

    class Meta:
        model = models.MaintenanceAnnouncement
        fields = [
            "url",
            "uuid",
            "name",
            "message",
            "maintenance_type",
            "maintenance_type_display",
            "external_reference_url",
            "state",
            "scheduled_start",
            "scheduled_end",
            "actual_start",
            "actual_end",
            "affected_offerings",
            "service_provider_name",
        ]
        read_only_fields = fields
        extra_kwargs = {
            "url": {
                "view_name": "public-maintenance-announcement-detail",
                "lookup_field": "uuid",
            },
        }


class MaintenanceAnnouncementOfferingTemplateSerializer(
    MaintenanceAnnouncementOfferingSerializer
):
    offering_name = serializers.CharField(read_only=True, source="offering.name")
    offering_uuid = serializers.UUIDField(read_only=True, source="offering.uuid")

    class Meta(MaintenanceAnnouncementOfferingSerializer.Meta):
        model = models.MaintenanceAnnouncementOfferingTemplate
        fields = [
            "url",
            "uuid",
            "maintenance_template",
            "offering",
            "offering_name",
            "offering_uuid",
            "impact_level",
            "impact_description",
        ]

        extra_kwargs = {
            "url": {
                "view_name": "maintenance-announcement-template-offering-detail",
                "lookup_field": "uuid",
            },
            "maintenance_template": {
                "view_name": "maintenance-announcement-template-detail",
                "lookup_field": "uuid",
            },
            "offering": {
                "lookup_field": "uuid",
                "view_name": "marketplace-provider-offering-detail",
            },
        }

    def validate_maintenance_template(self, value):
        user = self.context["request"].user
        if user.is_staff:
            return value
        if not permissions.has_maintenance_announcement_permission(
            self.context["request"], value.service_provider
        ):
            raise PermissionDenied(
                "You do not have permission to manage maintenance announcements "
                "for this service provider."
            )
        return value


class MaintenanceAnnouncementTemplateSerializer(MaintenanceAnnouncementSerializer):
    affected_offerings = MaintenanceAnnouncementOfferingTemplateSerializer(
        source="affected_offerings.all",
        many=True,
        read_only=True,
    )

    class Meta(MaintenanceAnnouncementSerializer.Meta):
        model = models.MaintenanceAnnouncementTemplate
        fields = [
            "url",
            "uuid",
            "name",
            "message",
            "maintenance_type",
            "service_provider",
            "affected_offerings",
        ]
        extra_kwargs = {
            "service_provider": {
                "lookup_field": "uuid",
                "view_name": "marketplace-service-provider-detail",
            },
            "url": {
                "view_name": "maintenance-announcement-template-detail",
                "lookup_field": "uuid",
            },
        }

    def create(self, validated_data):
        return serializers.HyperlinkedModelSerializer.create(self, validated_data)


class MaintenanceActionResponseSerializer(serializers.Serializer):
    """Serializer for maintenance action responses."""

    detail = serializers.CharField(
        help_text="Response message describing the action result"
    )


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
            previous = utils.deactivate_active_terms_of_service(
                instance.offering, exclude=instance
            )
        instance = super().update(instance, validated_data)
        if previous is not None:
            utils.log_terms_of_service_replaced(previous, instance)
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
            previous = utils.deactivate_active_terms_of_service(
                validated_data["offering"]
            )
        instance = super().create(validated_data)
        if previous is not None:
            utils.log_terms_of_service_replaced(previous, instance)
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


class CourseAccountSerializer(serializers.HyperlinkedModelSerializer):
    project = serializers.SlugRelatedField(
        queryset=structure_models.Project.available_objects.filter(
            kind=ProjectKind.COURSE,
        ),
        slug_field="uuid",
    )
    project_uuid = serializers.UUIDField(read_only=True, source="project.uuid")
    project_name = serializers.CharField(read_only=True, source="project.name")
    project_slug = serializers.CharField(read_only=True, source="project.slug")
    project_start_date = serializers.DateField(
        read_only=True, allow_null=True, source="project.start_date"
    )
    project_end_date = serializers.DateField(
        read_only=True, allow_null=True, source="project.end_date"
    )

    # user is SET_NULL on delete: a course account left over from a failed or
    # partial close can have user=None, so these must tolerate (and emit) null
    # rather than being silently dropped from the response (see get_attribute's
    # SkipField path for a read-only field with no default).
    user_uuid = serializers.UUIDField(
        read_only=True, source="user.uuid", allow_null=True, default=None
    )
    username = serializers.CharField(
        read_only=True, source="user.username", allow_null=True, default=None
    )

    customer_uuid = serializers.UUIDField(
        read_only=True, source="project.customer.uuid"
    )
    customer_name = serializers.CharField(
        read_only=True, source="project.customer.name"
    )

    state = serializers.SerializerMethodField()

    class Meta:
        model = models.CourseAccount
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "project",
            "project_uuid",
            "project_name",
            "project_slug",
            "project_start_date",
            "project_end_date",
            "user_uuid",
            "username",
            "customer_uuid",
            "customer_name",
            "state",
            "email",
            "description",
            "error_message",
            "error_traceback",
        )
        read_only_fields = [
            "error_message",
            "error_traceback",
        ]
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-course-account-detail",
            },
        }

    @extend_schema_field(serializers.ChoiceField(choices=CourseAccountState.labels))
    def get_state(self, course_account: models.CourseAccount) -> str:
        return course_account.get_state_display()

    def validate(self, attrs):
        super().validate(attrs)
        project: structure_models.Project = attrs["project"]
        if project.end_date is None:
            message = f"Unable to create a course account for a course project {project} without an end_date"
            logger.error(message)
            raise ValidationError(message)

        return attrs


class CourseAccountCreateNestedSerializer(serializers.HyperlinkedModelSerializer):
    class Meta:
        model = models.CourseAccount
        fields = (
            "email",
            "description",
        )


class CourseAccountsBulkCreateSerializer(serializers.Serializer):
    course_accounts = CourseAccountCreateNestedSerializer(many=True)
    project = serializers.SlugRelatedField(
        queryset=structure_models.Project.available_objects.filter(
            kind=ProjectKind.COURSE,
        ),
        slug_field="uuid",
    )

    def validate(self, attrs):
        super().validate(attrs)

        # Validate that course_accounts list is not empty
        if not attrs.get("course_accounts"):
            raise ValidationError({"course_accounts": "This field cannot be empty."})

        project: structure_models.Project = attrs["project"]
        if project.end_date is None:
            message = f"Unable to create a course account for a course project {project} without an end_date"
            logger.error(message)
            raise ValidationError(message)

        return attrs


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


class SoftwareCatalogSerializer(serializers.HyperlinkedModelSerializer):
    """Serializer for unified SoftwareCatalog model."""

    package_count = serializers.SerializerMethodField()
    version_count = serializers.SerializerMethodField()
    target_count = serializers.SerializerMethodField()
    catalog_type_display = serializers.CharField(
        source="get_catalog_type_display", read_only=True
    )
    supports_cpu_target_restrictions = serializers.BooleanField(read_only=True)

    class Meta:
        model = models.SoftwareCatalog
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "name",
            "version",
            "catalog_type",
            "catalog_type_display",
            "supports_cpu_target_restrictions",
            "source_url",
            "description",
            "metadata",
            "auto_update_enabled",
            "last_update_attempt",
            "last_successful_update",
            "update_errors",
            "package_count",
            "version_count",
            "target_count",
        )
        read_only_fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "catalog_type_display",
            "supports_cpu_target_restrictions",
            "last_update_attempt",
            "last_successful_update",
            "package_count",
            "version_count",
            "target_count",
        )
        extra_kwargs = {
            "url": {
                "view_name": "marketplace-software-catalog-detail",
                "lookup_field": "uuid",
            }
        }

    @extend_schema_field(serializers.IntegerField())
    def get_package_count(self, obj):
        """Get total number of packages in this catalog."""
        return obj.packages.count()

    @extend_schema_field(serializers.IntegerField())
    def get_version_count(self, obj):
        """Get total number of versions across all packages in this catalog."""
        return models.SoftwareVersion.objects.filter(package__catalog=obj).count()

    @extend_schema_field(serializers.IntegerField())
    def get_target_count(self, obj):
        """Get total number of targets across all versions in this catalog."""
        return models.SoftwareTarget.objects.filter(
            version__package__catalog=obj
        ).count()


class SoftwareCatalogImportSerializer(serializers.Serializer):
    """Input serializer for the import_catalog action."""

    name = serializers.ChoiceField(choices=["EESSI", "Spack"])


class SoftwareCatalogDiscoverSerializer(serializers.Serializer):
    """Read-only serializer for the discover action response schema."""

    name = serializers.CharField()
    catalog_type = serializers.CharField()
    latest_version = serializers.CharField()
    existing = serializers.BooleanField()
    existing_version = serializers.CharField(allow_null=True)
    update_available = serializers.BooleanField()


class SoftwareCatalogCpuTargetSerializer(serializers.Serializer):
    """CPU choice for linking a catalog to an offering.

    ``cpu_microarchitecture`` is the value to store in
    ``enabled_cpu_microarchitectures`` and to send as the
    ``cpu_microarchitecture`` filter. It matches ``SoftwareTarget.target_subtype``.
    """

    cpu_family = serializers.CharField()
    cpu_microarchitecture = serializers.CharField()
    full_arch = serializers.CharField()


class NestedSoftwareTargetSerializer(serializers.ModelSerializer):
    """Nested serializer for unified SoftwareTarget model."""

    # Declared explicitly so the schema renders an array; a bare JSONField is
    # mapped to a free-form object by JSONFieldExtension.
    gpu_architectures = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=_(
            "List of GPU architectures this target supports "
            "(e.g., ['nvidia/cc70', 'nvidia/cc90'])"
        ),
    )

    class Meta:
        model = models.SoftwareTarget
        fields = (
            "uuid",
            "target_type",
            "target_name",
            "target_subtype",
            "location",
            "metadata",
            "gpu_architectures",
        )


class SoftwareModuleSerializer(serializers.Serializer):
    module_name = serializers.CharField(required=False)
    module_version = serializers.CharField(required=False)


class SoftwareToolchainSerializer(serializers.Serializer):
    name = serializers.CharField(required=False)
    version = serializers.CharField(required=False)


class NestedSoftwareVersionSerializer(serializers.ModelSerializer):
    """Nested serializer for SoftwareVersion model."""

    targets = NestedSoftwareTargetSerializer(many=True, read_only=True)

    # Expose key EESSI fields at top level for convenience
    module = serializers.SerializerMethodField()
    required_modules = serializers.SerializerMethodField()
    extensions = serializers.SerializerMethodField()
    toolchain = serializers.SerializerMethodField()
    toolchain_families_compatibility = serializers.SerializerMethodField()

    class Meta:
        model = models.SoftwareVersion
        fields = (
            "uuid",
            "version",
            "module_version",
            "release_date",
            "targets",
            "module",
            "required_modules",
            "extensions",
            "toolchain",
            "toolchain_families_compatibility",
        )

    @extend_schema_field(SoftwareModuleSerializer(allow_null=True))
    def get_module(self, obj):
        """Return structured module info."""
        return obj.metadata.get("module", {})

    @extend_schema_field(serializers.ListField())
    def get_required_modules(self, obj):
        """Return structured required_modules list."""
        return obj.metadata.get("required_modules", [])

    @extend_schema_field(serializers.ListField())
    def get_extensions(self, obj):
        """Return extensions bundled with this version."""
        return obj.metadata.get("extensions", [])

    @extend_schema_field(SoftwareToolchainSerializer(allow_null=True))
    def get_toolchain(self, obj):
        """Return toolchain info."""
        return obj.metadata.get("toolchain", {})

    @extend_schema_field(serializers.ListField())
    def get_toolchain_families_compatibility(self, obj):
        """Return toolchain compatibility list."""
        return obj.metadata.get("toolchain_families_compatibility", [])


class NestedParentSoftwareSerializer(serializers.HyperlinkedModelSerializer):
    versions = serializers.SerializerMethodField()

    class Meta:
        model = models.SoftwarePackage
        fields = ("uuid", "name", "url", "versions")
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-software-package-detail",
            },
        }

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_versions(self, obj):
        return list(obj.versions.values_list("version", flat=True))


class SoftwarePackageSerializer(serializers.HyperlinkedModelSerializer):
    """Serializer for unified SoftwarePackage model."""

    catalog_name = serializers.CharField(source="catalog.name", read_only=True)
    catalog_version = serializers.CharField(source="catalog.version", read_only=True)
    catalog_type = serializers.CharField(source="catalog.catalog_type", read_only=True)
    catalog_type_display = serializers.CharField(
        source="catalog.get_catalog_type_display", read_only=True
    )
    version_count = serializers.SerializerMethodField()
    extension_count = serializers.SerializerMethodField()
    versions = NestedSoftwareVersionSerializer(many=True, read_only=True)
    parent_softwares = NestedParentSoftwareSerializer(many=True, read_only=True)
    extensions = NestedParentSoftwareSerializer(many=True, read_only=True)
    categories = serializers.ListField(child=serializers.CharField(), read_only=True)
    licenses = serializers.ListField(child=serializers.CharField(), read_only=True)
    maintainers = serializers.ListField(child=serializers.CharField(), read_only=True)

    class Meta:
        model = models.SoftwarePackage
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "catalog",
            "name",
            "description",
            "homepage",
            "categories",
            "licenses",
            "maintainers",
            "is_extension",
            "parent_softwares",
            "extensions",
            "catalog_name",
            "catalog_version",
            "catalog_type",
            "catalog_type_display",
            "version_count",
            "extension_count",
            "versions",
        )
        read_only_fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "catalog_name",
            "catalog_version",
            "catalog_type",
            "catalog_type_display",
            "version_count",
            "extension_count",
            "versions",
        )
        extra_kwargs = {
            "url": {
                "view_name": "marketplace-software-package-detail",
                "lookup_field": "uuid",
            },
            "catalog": {
                "view_name": "marketplace-software-catalog-detail",
                "lookup_field": "uuid",
            },
        }

    @extend_schema_field(serializers.IntegerField())
    def get_version_count(self, obj):
        """Get number of versions for this package."""
        return obj.versions.count()

    @extend_schema_field(serializers.IntegerField())
    def get_extension_count(self, obj):
        """Get number of extension packages for this package."""
        return obj.extension_count


class SoftwareVersionSerializer(serializers.HyperlinkedModelSerializer):
    """Serializer for unified SoftwareVersion model."""

    package_name = serializers.CharField(source="package.name", read_only=True)
    catalog_type = serializers.CharField(
        source="package.catalog.catalog_type", read_only=True
    )
    target_count = serializers.SerializerMethodField()

    # Expose key EESSI fields at top level for convenience
    module = serializers.SerializerMethodField()
    required_modules = serializers.SerializerMethodField()
    extensions = serializers.SerializerMethodField()
    toolchain = serializers.SerializerMethodField()
    toolchain_families_compatibility = serializers.SerializerMethodField()

    class Meta:
        model = models.SoftwareVersion
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "version",
            "module_version",
            "release_date",
            "dependencies",
            "metadata",
            "package_name",
            "catalog_type",
            "target_count",
            "module",
            "required_modules",
            "extensions",
            "toolchain",
            "toolchain_families_compatibility",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {
                "view_name": "marketplace-software-version-detail",
                "lookup_field": "uuid",
            }
        }

    @extend_schema_field(serializers.IntegerField())
    def get_target_count(self, obj):
        """Get number of targets for this version."""
        return obj.targets.count()

    @extend_schema_field(SoftwareModuleSerializer(allow_null=True))
    def get_module(self, obj):
        """Return structured module info."""
        return obj.metadata.get("module", {})

    @extend_schema_field(serializers.ListField())
    def get_required_modules(self, obj):
        """Return structured required_modules list."""
        return obj.metadata.get("required_modules", [])

    @extend_schema_field(serializers.ListField())
    def get_extensions(self, obj):
        """Return extensions bundled with this version."""
        return obj.metadata.get("extensions", [])

    @extend_schema_field(SoftwareToolchainSerializer(allow_null=True))
    def get_toolchain(self, obj):
        """Return toolchain info."""
        return obj.metadata.get("toolchain", {})

    @extend_schema_field(serializers.ListField())
    def get_toolchain_families_compatibility(self, obj):
        """Return toolchain compatibility list."""
        return obj.metadata.get("toolchain_families_compatibility", [])


class SoftwareTargetSerializer(serializers.HyperlinkedModelSerializer):
    """Serializer for unified SoftwareTarget model."""

    # Declared explicitly so the schema renders an array; a bare JSONField is
    # mapped to a free-form object by JSONFieldExtension. `read_only` is set
    # here rather than inherited from Meta.read_only_fields, which DRF applies
    # via extra_kwargs and therefore never reaches a declared field.
    gpu_architectures = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        help_text=_(
            "List of GPU architectures this target supports "
            "(e.g., ['nvidia/cc70', 'nvidia/cc90'])"
        ),
    )

    class Meta:
        model = models.SoftwareTarget
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "target_type",
            "target_name",
            "target_subtype",
            "location",
            "metadata",
            "gpu_architectures",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {
                "view_name": "marketplace-software-target-detail",
                "lookup_field": "uuid",
            }
        }


class OfferingSoftwareCatalogSerializer(serializers.ModelSerializer):
    """Serializer for OfferingSoftwareCatalog model."""

    offering_name = serializers.CharField(source="offering.name", read_only=True)
    catalog_name = serializers.CharField(source="catalog.name", read_only=True)
    catalog_version = serializers.CharField(source="catalog.version", read_only=True)
    offering = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.Offering.objects.all()
    )
    catalog = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.SoftwareCatalog.objects.all()
    )
    partition = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.OfferingPartition.objects.all(),
        required=False,
        allow_null=True,
    )
    partition_name = serializers.CharField(
        source="partition.partition_name", read_only=True
    )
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
            "created",
            "modified",
            "offering",
            "catalog",
            "offering_name",
            "catalog_name",
            "catalog_version",
            "enabled_cpu_family",
            "enabled_cpu_microarchitectures",
            "partition",
            "partition_name",
        )

    def validate(self, attrs):
        partition = attrs.get("partition")
        if partition and partition.offering_id != attrs["offering"].id:
            raise serializers.ValidationError(
                {"partition": _("Partition does not belong to this offering.")}
            )
        return attrs


class OfferingSoftwareCatalogUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating OfferingSoftwareCatalog model."""

    offering_catalog_uuid = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.OfferingSoftwareCatalog.objects.all(),
        write_only=True,
    )
    catalog = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.SoftwareCatalog.objects.all()
    )
    partition = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.OfferingPartition.objects.all(),
        required=False,
        allow_null=True,
    )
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
            "offering_catalog_uuid",
            "catalog",
            "enabled_cpu_family",
            "enabled_cpu_microarchitectures",
            "partition",
        )

    def validate_catalog(self, catalog):
        already_linked = (
            models.OfferingSoftwareCatalog.objects.filter(
                offering_id=self.instance.offering_id, catalog=catalog
            )
            .exclude(pk=self.instance.pk)
            .exists()
        )
        if already_linked:
            raise serializers.ValidationError(
                _("This software catalog is already linked to the offering.")
            )
        return catalog

    def validate_partition(self, partition):
        if partition and partition.offering_id != self.instance.offering_id:
            raise serializers.ValidationError(
                _("Partition does not belong to this offering.")
            )
        return partition


class OfferingPartitionUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating OfferingPartition model."""

    partition_uuid = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.OfferingPartition.objects.all(),
        write_only=True,
    )

    class Meta:
        model = models.OfferingPartition
        fields = (
            "partition_uuid",
            "partition_name",
            "cpu_arch",
            "gpu_arch",
            "cpu_bind",
            "def_cpu_per_gpu",
            "max_cpus_per_node",
            "max_cpus_per_socket",
            "def_mem_per_cpu",
            "def_mem_per_gpu",
            "def_mem_per_node",
            "max_mem_per_cpu",
            "max_mem_per_node",
            "default_time",
            "max_time",
            "grace_time",
            "max_nodes",
            "min_nodes",
            "exclusive_topo",
            "exclusive_user",
            "priority_tier",
            "qos",
            "req_resv",
        )


class OfferingPartitionSerializer(serializers.ModelSerializer):
    """Serializer for OfferingPartition model."""

    offering_name = serializers.CharField(source="offering.name", read_only=True)
    offering = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.Offering.objects.all()
    )
    qos_options = NestedPartitionQoSSerializer(many=True, read_only=True)

    class Meta:
        model = models.OfferingPartition
        fields = (
            "uuid",
            "created",
            "modified",
            "offering",
            "offering_name",
            "partition_name",
            "cpu_arch",
            "gpu_arch",
            "cpu_bind",
            "def_cpu_per_gpu",
            "max_cpus_per_node",
            "max_cpus_per_socket",
            "def_mem_per_cpu",
            "def_mem_per_gpu",
            "def_mem_per_node",
            "max_mem_per_cpu",
            "max_mem_per_node",
            "default_time",
            "max_time",
            "grace_time",
            "max_nodes",
            "min_nodes",
            "exclusive_topo",
            "exclusive_user",
            "priority_tier",
            "qos",
            "qos_options",
            "req_resv",
        )
        read_only_fields = ("uuid", "created", "modified")
        extra_kwargs = {
            "url": {
                "view_name": "marketplace-offering-partition-detail",
                "lookup_field": "uuid",
            }
        }


class RemovePartitionSerializer(serializers.Serializer):
    partition_uuid = serializers.UUIDField()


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


class ResourceProvisioningStatsSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the offering"
    )
    offering_name = serializers.CharField(
        read_only=True, help_text="Name of the offering"
    )
    service_provider_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the service provider"
    )
    service_provider_name = serializers.CharField(
        read_only=True, help_text="Name of the service provider"
    )
    provisioning_count = serializers.IntegerField(
        read_only=True, help_text="Total finished provisioning attempts (DONE + ERRED)"
    )
    provisioning_success_count = serializers.IntegerField(
        read_only=True, help_text="Total successful provisioning attempts (DONE)"
    )
    provisioning_error_count = serializers.IntegerField(
        read_only=True, help_text="Total failed provisioning attempts (ERRED)"
    )
    provisioning_in_progress_count = serializers.IntegerField(
        read_only=True, help_text="Total currently in-progress provisioning attempts"
    )
    provisioning_success_rate = serializers.FloatField(
        read_only=True, help_text="Rate of successful provisioning (0.0 to 1.0)"
    )
    avg_provisioning_duration = serializers.FloatField(
        read_only=True,
        help_text="Average duration in seconds from Executing to Terminal state",
    )
    avg_pending_duration = serializers.FloatField(
        read_only=True,
        help_text="Average duration in seconds from Creation to Executing state",
    )


# Site Agent Configuration Serializers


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
    offerings = models.Offering.objects.filter(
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
        offerings = offerings.exclude(state=models.Offering.States.ARCHIVED)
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
    waldur_api_url = serializers.URLField(
        required=False,
        allow_blank=True,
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


class ResourceMissingUsageSerializer(serializers.ModelSerializer):
    """Serializer for resources with missing usage reports."""

    state = serializers.CharField(read_only=True, source="get_state_display")
    offering_name = serializers.ReadOnlyField(source="offering.name")
    offering_uuid = serializers.ReadOnlyField(source="offering.uuid")
    provider_name = serializers.ReadOnlyField(source="offering.customer.name")
    provider_uuid = serializers.ReadOnlyField(source="offering.customer.uuid")
    customer_name = serializers.ReadOnlyField(source="project.customer.name")
    customer_uuid = serializers.ReadOnlyField(source="project.customer.uuid")
    project_name = serializers.ReadOnlyField(source="project.name")
    project_uuid = serializers.ReadOnlyField(source="project.uuid")
    last_usage_date = serializers.DateTimeField(
        allow_null=True, help_text="Date of the last usage report"
    )
    days_since_last_report = serializers.SerializerMethodField(
        help_text="Number of days since last usage report"
    )

    class Meta:
        model = models.Resource
        fields = (
            "uuid",
            "name",
            "state",
            "created",
            "offering_name",
            "offering_uuid",
            "provider_name",
            "provider_uuid",
            "customer_name",
            "customer_uuid",
            "project_name",
            "project_uuid",
            "last_usage_date",
            "days_since_last_report",
        )

    @staticmethod
    def eager_load(queryset, request=None):
        return queryset.select_related(
            "offering",
            "offering__customer",
            "project",
            "project__customer",
        )

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_days_since_last_report(self, resource):
        if resource.last_usage_date:
            return (timezone.now() - resource.last_usage_date).days
        return None

    def get_name(self, resource):
        return resource.name or "Unnamed Resource"


class DailyOrderStatsSerializer(serializers.Serializer):
    """Serializer for daily aggregated order statistics."""

    date = serializers.DateField(help_text="Date of the statistics")
    total = serializers.IntegerField(help_text="Total number of orders")
    total_cost = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        allow_null=True,
        help_text="Total cost of orders",
    )
    revenue = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        allow_null=True,
        help_text="Revenue from create/update orders",
    )
    by_state = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Order counts grouped by state",
    )
    by_type = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Order counts grouped by type",
    )


class OrderStatsSummarySerializer(serializers.Serializer):
    """Serializer for order summary statistics."""

    total = serializers.IntegerField(help_text="Total number of orders")
    total_cost = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        allow_null=True,
        help_text="Total cost of orders",
    )
    total_revenue = serializers.DecimalField(
        max_digits=20,
        decimal_places=2,
        allow_null=True,
        help_text="Total revenue from create/update orders",
    )
    pending = serializers.IntegerField(help_text="Number of pending orders")
    executing = serializers.IntegerField(help_text="Number of executing orders")
    done = serializers.IntegerField(help_text="Number of completed orders")
    erred = serializers.IntegerField(help_text="Number of erred orders")
    canceled = serializers.IntegerField(help_text="Number of canceled orders")
    rejected = serializers.IntegerField(help_text="Number of rejected orders")


class OrderStatsResponseSerializer(serializers.Serializer):
    """Comprehensive order statistics response."""

    summary = OrderStatsSummarySerializer(help_text="Summary statistics")
    by_state = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Total order counts grouped by state",
    )
    by_type = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Total order counts grouped by type",
    )
    daily = DailyOrderStatsSerializer(many=True, help_text="Daily breakdown")


# Maintenance reporting serializers


class MaintenanceStatsSummarySerializer(serializers.Serializer):
    """Summary statistics for maintenance announcements."""

    total = serializers.IntegerField(
        help_text="Total number of maintenance announcements"
    )
    active = serializers.IntegerField(
        help_text="Number of currently active maintenances"
    )
    scheduled = serializers.IntegerField(help_text="Number of scheduled maintenances")
    completed = serializers.IntegerField(help_text="Number of completed maintenances")
    average_duration_hours = serializers.FloatField(
        allow_null=True, help_text="Average duration of completed maintenances in hours"
    )
    on_time_completion_rate = serializers.FloatField(
        allow_null=True, help_text="Percentage of maintenances completed on time"
    )
    on_time_rate_15min = serializers.FloatField(
        allow_null=True,
        help_text="Fraction (0-1) of completed maintenances that finished within "
        "15 minutes of their scheduled end",
    )
    avg_overrun_hours = serializers.FloatField(
        allow_null=True,
        help_text="Mean overrun in hours across completed maintenances that ran "
        "past their scheduled end",
    )
    emergency_count = serializers.IntegerField(
        help_text="Number of emergency-type maintenances in the window"
    )


class DailyMaintenanceStatsSerializer(serializers.Serializer):
    """Daily maintenance statistics."""

    date = serializers.DateField(help_text="Date")
    count = serializers.IntegerField(help_text="Number of maintenances on this day")
    by_state = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Maintenance counts grouped by state",
    )


class MaintenanceProviderStatsSerializer(serializers.Serializer):
    """Maintenance statistics per provider."""

    uuid = serializers.CharField(help_text="Service provider UUID")
    name = serializers.CharField(help_text="Service provider name")
    total = serializers.IntegerField(help_text="Total maintenances")
    active = serializers.IntegerField(help_text="Active maintenances")
    scheduled = serializers.IntegerField(help_text="Scheduled maintenances")
    completed = serializers.IntegerField(help_text="Completed maintenances")


class MaintenanceStatsResponseSerializer(serializers.Serializer):
    """Comprehensive maintenance statistics response for reporting dashboards."""

    summary = MaintenanceStatsSummarySerializer(help_text="Summary statistics")
    by_state = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Total counts grouped by state",
    )
    by_type = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Total counts grouped by maintenance type",
    )
    by_impact_level = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Total counts grouped by max impact level",
    )
    daily = DailyMaintenanceStatsSerializer(many=True, help_text="Daily breakdown")
    providers = MaintenanceProviderStatsSerializer(
        many=True, help_text="Statistics per provider"
    )


# Provider reporting serializers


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


# Report summary serializers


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


class ResourcesGeographySummarySerializer(serializers.Serializer):
    """Summary statistics for resource geographic distribution."""

    total_resources = serializers.IntegerField(
        help_text="Total number of active resources"
    )
    countries_count = serializers.IntegerField(
        help_text="Number of countries with active resources"
    )
    org_groups_count = serializers.IntegerField(
        help_text="Number of organization groups with active resources"
    )
    offerings_count = serializers.IntegerField(
        help_text="Number of offerings with active resources"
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


# Extended stats report serializers


class ResourceUsageByOrgTypeSerializer(serializers.Serializer):
    """Resource usage grouped by creator's organization type."""

    organization_type = serializers.CharField(
        allow_null=True, help_text="SCHAC organization type URN"
    )
    component_type = serializers.CharField(help_text="Component type (e.g., cpu, gpu)")
    usage = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total usage for this component"
    )
    resource_count = serializers.IntegerField(help_text="Number of resources")


class ResourceUsageByCustomerSerializer(serializers.Serializer):
    """Full resource breakdown per customer."""

    customer_uuid = serializers.UUIDField(help_text="UUID of the customer")
    customer_name = serializers.CharField(help_text="Name of the customer")
    customer_abbreviation = serializers.CharField(
        allow_null=True, help_text="Abbreviation of the customer"
    )
    resources_ok = serializers.IntegerField(help_text="Number of OK resources")
    resources_erred = serializers.IntegerField(help_text="Number of erred resources")
    resources_total = serializers.IntegerField(
        help_text="Total number of active resources"
    )
    total_cost = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total cost of resources"
    )
    usages = serializers.DictField(
        child=serializers.DecimalField(max_digits=20, decimal_places=2),
        help_text="Component usages keyed by component type",
    )
    limits = serializers.DictField(
        child=LimitValueField(),
        help_text="Resource limits keyed by limit name",
    )


class ResourceUsageByAffiliationSerializer(serializers.Serializer):
    """Resource usage grouped by creator's affiliation."""

    affiliation = serializers.CharField(help_text="User affiliation value")
    component_type = serializers.CharField(help_text="Component type")
    total_usage = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total usage"
    )
    total_cost = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total cost"
    )
    resource_count = serializers.IntegerField(help_text="Number of resources")


class AggregatedUsageTrendSerializer(serializers.Serializer):
    """Aggregated usage data per month for trends reporting."""

    period = serializers.CharField(help_text="Period in YYYY-MM format")
    year = serializers.IntegerField(help_text="Year")
    month = serializers.IntegerField(help_text="Month (1-12)")
    total_usage = serializers.DecimalField(
        max_digits=20, decimal_places=2, help_text="Total usage across all components"
    )
    resource_count = serializers.IntegerField(
        help_text="Number of distinct resources with usage"
    )
    component_count = serializers.IntegerField(
        help_text="Number of component usage records"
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


# ---------------------------------------------------------------------------
# Per-offering usage stats — backs the components-usage / -timeseries /
# -by-project nested viewsets registered under customers/<uuid>/ and
# projects/<uuid>/.
# ---------------------------------------------------------------------------


class ComponentStatsPerOfferingSerializer(serializers.Serializer):
    type = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    description = serializers.CharField(read_only=True)
    measured_unit = serializers.CharField(read_only=True)
    billing_type = serializers.CharField(read_only=True)
    usage = serializers.FloatField(read_only=True)
    limit_usage = serializers.FloatField(read_only=True)
    usage_terminated = serializers.FloatField(
        read_only=True,
        help_text="Part of usage that came from terminated resources.",
    )
    limit_usage_terminated = serializers.FloatField(
        read_only=True,
        help_text="Part of limit_usage that came from terminated resources.",
    )
    limit = serializers.FloatField(read_only=True, allow_null=True)
    offering_name = serializers.CharField(read_only=True)
    offering_uuid = serializers.UUIDField(read_only=True)
    limit_period = serializers.CharField(read_only=True, allow_null=True)
    current_period_label = serializers.CharField(read_only=True)
    current_period_start = serializers.DateField(read_only=True, allow_null=True)
    current_period_end = serializers.DateField(read_only=True, allow_null=True)


class ComponentsUsageStatsPerOfferingSerializer(serializers.Serializer):
    components = ComponentStatsPerOfferingSerializer(many=True, read_only=True)


class UsageTimeseriesBucketSerializer(serializers.Serializer):
    billing_period = serializers.DateField(read_only=True)
    usage = serializers.FloatField(read_only=True)
    usage_terminated = serializers.FloatField(
        read_only=True,
        help_text="Part of usage that came from terminated resources.",
    )


class OfferingUsageTimeseriesSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(read_only=True)
    offering_name = serializers.CharField(read_only=True)
    type = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    measured_unit = serializers.CharField(read_only=True)
    billing_type = serializers.CharField(read_only=True)
    limit_period = serializers.CharField(read_only=True, allow_null=True)
    limit = serializers.FloatField(read_only=True, allow_null=True)
    current_period_label = serializers.CharField(read_only=True)
    current_period_start = serializers.DateField(read_only=True, allow_null=True)
    current_period_end = serializers.DateField(read_only=True, allow_null=True)
    today = serializers.DateField(read_only=True)
    buckets = UsageTimeseriesBucketSerializer(many=True, read_only=True)


class ProjectUsageEntrySerializer(serializers.Serializer):
    project_uuid = serializers.UUIDField(read_only=True)
    project_name = serializers.CharField(read_only=True)
    is_removed = serializers.BooleanField(read_only=True)
    usage = serializers.FloatField(read_only=True)
    usage_terminated = serializers.FloatField(
        read_only=True,
        help_text="Part of usage that came from terminated resources.",
    )
    buckets = UsageTimeseriesBucketSerializer(many=True, read_only=True)


class OfferingUsageByProjectSerializer(serializers.Serializer):
    offering_uuid = serializers.UUIDField(read_only=True)
    offering_name = serializers.CharField(read_only=True)
    type = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    measured_unit = serializers.CharField(read_only=True)
    billing_type = serializers.CharField(read_only=True)
    limit_period = serializers.CharField(read_only=True, allow_null=True)
    limit = serializers.FloatField(read_only=True, allow_null=True)
    current_period_label = serializers.CharField(read_only=True)
    current_period_start = serializers.DateField(read_only=True, allow_null=True)
    current_period_end = serializers.DateField(read_only=True, allow_null=True)
    today = serializers.DateField(read_only=True)
    total_usage = serializers.FloatField(read_only=True)
    projects = ProjectUsageEntrySerializer(many=True, read_only=True)


class ProjectOrderAutoApprovalSerializer(serializers.HyperlinkedModelSerializer):
    project = serializers.HyperlinkedRelatedField(
        view_name="project-detail",
        lookup_field="uuid",
        queryset=structure_models.Project.available_objects.all(),
    )
    project_name = serializers.ReadOnlyField(source="project.name")
    project_uuid = serializers.ReadOnlyField(source="project.uuid")
    customer_name = serializers.ReadOnlyField(source="project.customer.name")
    customer_uuid = serializers.ReadOnlyField(source="project.customer.uuid")
    created_by_uuid = serializers.ReadOnlyField(source="created_by.uuid")
    created_by_username = serializers.ReadOnlyField(source="created_by.username")
    created_by_full_name = serializers.ReadOnlyField(source="created_by.full_name")
    modified_by_uuid = serializers.ReadOnlyField(source="modified_by.uuid")
    modified_by_username = serializers.ReadOnlyField(source="modified_by.username")
    modified_by_full_name = serializers.ReadOnlyField(source="modified_by.full_name")

    class Meta:
        model = models.ProjectOrderAutoApproval
        fields = (
            "uuid",
            "url",
            "project",
            "project_name",
            "project_uuid",
            "customer_name",
            "customer_uuid",
            "monthly_cost_limit",
            "enabled",
            "created",
            "modified",
            "created_by_uuid",
            "created_by_username",
            "created_by_full_name",
            "modified_by_uuid",
            "modified_by_username",
            "modified_by_full_name",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-project-order-auto-approval-detail",
            },
        }

    def validate_monthly_cost_limit(self, value):
        if value <= 0:
            raise serializers.ValidationError(
                _("Monthly cost limit must be greater than zero.")
            )
        return value

    def validate_project(self, project):
        if getattr(project, "is_removed", False):
            raise serializers.ValidationError(_("Project is removed."))
        if project.customer.blocked or project.customer.archived:
            raise serializers.ValidationError(_("Organization is blocked or archived."))
        if (
            self.instance is None
            and models.ProjectOrderAutoApproval.objects.filter(project=project).exists()
        ):
            raise serializers.ValidationError(
                _("An auto-approval rule already exists for this project.")
            )
        return project

    def create(self, validated_data):
        validated_data["created_by"] = self.context["request"].user
        return super().create(validated_data)

    def update(self, instance, validated_data):
        validated_data.pop("project", None)
        validated_data["modified_by"] = self.context["request"].user
        return super().update(instance, validated_data)


class UserHasResourceAccessSerializer(serializers.Serializer):
    has_access = serializers.BooleanField(read_only=True)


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


# --- Offering merges ---------------------------------------------------------
#
# The merge engine stores its preview, verification and progress as JSON on
# the record. These serializers describe those documents, so the API schema,
# and the SDK generated from it, type them instead of exposing free-form JSON.


class OfferingMergeIssueSerializer(serializers.Serializer):
    code = serializers.CharField(help_text="Machine-readable reason.")
    message = serializers.CharField()
    details = serializers.DictField(
        help_text="Issue-specific details: offerings, plans, keys or counts."
    )


class OfferingMergeSummariesSerializer(serializers.Serializer):
    components = serializers.IntegerField(
        help_text="Components whose monthly usage summaries are recomputed."
    )
    periods = serializers.ListField(
        child=serializers.CharField(), help_text="Months recomputed, as YYYY-MM."
    )


class OfferingMergeInvoicePreviewSerializer(serializers.Serializer):
    policy = serializers.CharField(help_text="The merge's invoice_policy.")
    to_rewrite = serializers.IntegerField(
        help_text="Invoice items whose snapshot the chosen policy rewrites."
    )
    to_rewrite_by_policy = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Invoice items each policy would rewrite.",
    )
    on_closed_invoices = serializers.IntegerField()
    kept_on_closed_invoices = serializers.IntegerField()


class OfferingMergeEntrySerializer(serializers.Serializer):
    """One coverage registry entry: what it holds, what happens, how many rows."""

    label = serializers.CharField(
        help_text="Coverage registry entry, as model.Field label."
    )
    area = serializers.ChoiceField(
        choices=offering_merge_coverage.AREAS,
        help_text="Part of the service the rows belong to.",
    )
    area_title = serializers.CharField(help_text="The area, for a human reader.")
    effect = serializers.ChoiceField(
        choices=offering_merge_coverage.EFFECTS,
        help_text="What the merge does to the rows.",
    )
    effect_title = serializers.CharField(help_text="The effect, for a human reader.")
    count = serializers.IntegerField(help_text="Rows the entry covers.")
    left_on_source = serializers.IntegerField(
        help_text="Of those, rows that stay on a source because the target has "
        "them already."
    )
    can_list_rows = serializers.BooleanField(
        help_text="Whether the affected endpoint can list the rows one by one."
    )


class OfferingMergeAffectedRowSerializer(serializers.Serializer):
    """One row a merge changes, or deliberately leaves on the archived source."""

    id = serializers.IntegerField(help_text="Primary key of the row.")
    uuid = serializers.CharField(
        allow_null=True, help_text="The object's UUID, when it has one."
    )
    model = serializers.CharField(help_text="Model label of the row.")
    field = serializers.CharField(help_text="Column the merge writes.")
    description = serializers.CharField(
        help_text="The object described in names rather than primary keys."
    )
    old_value = serializers.CharField(
        allow_null=True, help_text="The current value, resolved to a name."
    )
    new_value = serializers.CharField(
        allow_null=True,
        help_text="The value after the merge; null when the row does not change.",
    )
    kept_on_source = serializers.BooleanField(
        help_text="Whether the row stays with the archived source instead of moving."
    )


class OfferingMergePreviewSerializer(serializers.Serializer):
    target = serializers.CharField(help_text="Target offering UUID.")
    sources = serializers.ListField(
        child=serializers.CharField(), help_text="Source offering UUIDs."
    )
    counts = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Rows per coverage registry entry (model.Field label).",
    )
    entries = OfferingMergeEntrySerializer(
        many=True,
        help_text="The same counts, grouped by area and classified by effect.",
    )
    left_on_source = serializers.DictField(
        child=serializers.IntegerField(),
        help_text="Rows that stay on a source because the target has them already.",
    )
    summaries_to_recompute = OfferingMergeSummariesSerializer()
    invoice_items = OfferingMergeInvoicePreviewSerializer()
    blockers = OfferingMergeIssueSerializer(many=True)
    warnings = OfferingMergeIssueSerializer(many=True)


class OfferingMergeCheckSerializer(serializers.Serializer):
    code = serializers.CharField()
    passed = serializers.BooleanField()
    details = serializers.DictField()


class OfferingMergeExecuteInvoiceReportSerializer(
    OfferingMergeInvoicePreviewSerializer
):
    rewritten = serializers.IntegerField()
    last_item_id = serializers.IntegerField(
        help_text="The newest invoice item at the merge; undo moves back later ones."
    )


class OfferingMergeSkippedInvoiceItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    reason = serializers.CharField()


class OfferingMergeUndoInvoiceReportSerializer(serializers.Serializer):
    policy = serializers.CharField(help_text="The merge's invoice_policy.")
    restored = serializers.IntegerField()
    moved_back = serializers.IntegerField()
    skipped = OfferingMergeSkippedInvoiceItemSerializer(many=True)


class OfferingMergeExecuteReportSerializer(serializers.Serializer):
    passed = serializers.BooleanField()
    checked_at = serializers.DateTimeField()
    checks = OfferingMergeCheckSerializer(many=True)
    invoice_items = OfferingMergeExecuteInvoiceReportSerializer()


class OfferingMergeUndoReportSerializer(serializers.Serializer):
    passed = serializers.BooleanField()
    checked_at = serializers.DateTimeField()
    checks = OfferingMergeCheckSerializer(many=True)
    invoice_items = OfferingMergeUndoInvoiceReportSerializer()


class OfferingMergeVerificationSerializer(serializers.Serializer):
    stage = serializers.ChoiceField(
        choices=(("execute", "Execute"), ("undo", "Undo")),
        help_text="The latest verified stage; passed follows it.",
    )
    passed = serializers.BooleanField()
    execute = OfferingMergeExecuteReportSerializer(required=False)
    undo = OfferingMergeUndoReportSerializer(required=False)


class OfferingMergeProgressSerializer(serializers.Serializer):
    step = serializers.CharField(
        help_text="Registry entry label or phase being run, or 'done'."
    )
    steps_done = serializers.IntegerField()
    steps_total = serializers.IntegerField()
    rows_done = serializers.IntegerField()
    rows_total = serializers.IntegerField()
    updated_at = serializers.DateTimeField()


class OfferingMergeOfferingSerializer(serializers.Serializer):
    uuid = serializers.UUIDField()
    name = serializers.CharField()
    state = serializers.CharField(source="get_state_display")


class OfferingMergeSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.HyperlinkedModelSerializer
):
    sources = serializers.SlugRelatedField(
        slug_field="uuid",
        many=True,
        queryset=models.Offering.objects.all(),
        help_text="Offerings whose resources and history move to the target.",
    )
    target = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.Offering.objects.all()
    )
    source_offerings = OfferingMergeOfferingSerializer(
        source="sources", many=True, read_only=True
    )
    target_offering = OfferingMergeOfferingSerializer(source="target", read_only=True)
    created_by = serializers.SlugRelatedField(
        slug_field="uuid", read_only=True, allow_null=True
    )
    created_by_full_name = serializers.CharField(
        source="created_by.full_name", read_only=True, allow_null=True
    )
    plan_mapping = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text="Source plan UUID to target plan UUID.",
    )
    component_mapping = serializers.DictField(
        child=serializers.DictField(child=serializers.CharField()),
        required=False,
        help_text="Per source offering UUID: source component type to target "
        "component type.",
    )
    attribute_key_mapping = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        help_text="Order and resource answer key renames: old key to new key.",
    )
    preview = serializers.SerializerMethodField()
    verification = serializers.SerializerMethodField()
    progress = serializers.SerializerMethodField()

    class Meta:
        model = models.OfferingMerge
        fields = (
            "url",
            "uuid",
            "created",
            "modified",
            "state",
            "sources",
            "target",
            "source_offerings",
            "target_offering",
            "created_by",
            "created_by_full_name",
            "plan_mapping",
            "component_mapping",
            "attribute_key_mapping",
            "invoice_policy",
            "preview",
            "verification",
            "progress",
            "error_message",
        )
        read_only_fields = ("uuid", "created", "modified", "state", "error_message")
        extra_kwargs = {"url": {"lookup_field": "uuid"}}

    @extend_schema_field(OfferingMergePreviewSerializer(allow_null=True))
    def get_preview(self, merge):
        return merge.preview or None

    @extend_schema_field(OfferingMergeVerificationSerializer(allow_null=True))
    def get_verification(self, merge):
        return merge.verification or None

    @extend_schema_field(OfferingMergeProgressSerializer(allow_null=True))
    def get_progress(self, merge):
        return merge.progress or None

    def validate(self, attrs):
        instance = self.instance
        sources = attrs.get("sources")
        if sources is None:
            sources = list(instance.sources.all()) if instance else []
        target = attrs.get("target") or (instance.target if instance else None)
        if not sources:
            raise serializers.ValidationError(
                {"sources": _("Select at least one source offering.")}
            )
        if target in sources:
            raise serializers.ValidationError(
                {"target": _("The target cannot also be a source.")}
            )

        def current(name):
            if name in attrs:
                return attrs[name]
            return getattr(instance, name) if instance else {}

        attrs["plan_mapping"] = self._validate_plan_mapping(
            current("plan_mapping") or {}, sources, target
        )
        attrs["component_mapping"] = self._validate_component_mapping(
            current("component_mapping") or {}, sources, target
        )
        return attrs

    def _validate_plan_mapping(self, mapping, sources, target):
        source_plans = {
            plan_uuid.hex
            for plan_uuid in models.Plan.objects.filter(
                offering__in=sources
            ).values_list("uuid", flat=True)
        }
        target_plans = {
            plan_uuid.hex for plan_uuid in target.plans.values_list("uuid", flat=True)
        }
        normalized, errors = {}, []
        for key, value in mapping.items():
            source_uuid, target_uuid = _uuid_hex(key), _uuid_hex(value)
            if source_uuid not in source_plans:
                errors.append(_("%s is not a plan of a source offering.") % key)
            elif target_uuid not in target_plans:
                errors.append(_("%s is not a plan of the target offering.") % value)
            else:
                normalized[source_uuid] = target_uuid
        if errors:
            raise serializers.ValidationError({"plan_mapping": errors})
        return normalized

    def _validate_component_mapping(self, mapping, sources, target):
        sources_by_uuid = {source.uuid.hex: source for source in sources}
        target_types = set(target.components.values_list("type", flat=True))
        normalized, errors = {}, []
        for key, types in mapping.items():
            source = sources_by_uuid.get(_uuid_hex(key))
            if source is None:
                errors.append(_("%s is not a source offering.") % key)
                continue
            source_types = set(source.components.values_list("type", flat=True))
            for source_type, target_type in types.items():
                if source_type not in source_types:
                    errors.append(
                        _("%(type)s is not a component of %(offering)s.")
                        % {"type": source_type, "offering": source.name}
                    )
                elif target_type not in target_types:
                    errors.append(
                        _("%s is not a component of the target offering.") % target_type
                    )
            normalized[source.uuid.hex] = dict(types)
        if errors:
            raise serializers.ValidationError({"component_mapping": errors})
        return normalized


def _uuid_hex(value) -> str | None:
    try:
        return uuid_lib.UUID(str(value)).hex
    except (TypeError, ValueError, AttributeError):
        return None


class OfferingMergeExecuteSerializer(serializers.Serializer):
    acknowledged_warnings = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text="Codes of every warning in the stored preview.",
    )


class OfferingMergeRefusalSerializer(serializers.Serializer):
    detail = serializers.CharField()
    missing_acknowledgements = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    blockers = OfferingMergeIssueSerializer(many=True, required=False)


class OfferingMergeSuggestMappingQuerySerializer(serializers.Serializer):
    sources = serializers.CharField(
        help_text="Source offering UUIDs, comma-separated or repeated."
    )
    target = serializers.UUIDField(help_text="Target offering UUID.")


class OfferingMergeUnmatchedPlanSerializer(serializers.Serializer):
    offering_uuid = serializers.CharField()
    plan_uuid = serializers.CharField()
    name = serializers.CharField()


class OfferingMergeUnmatchedComponentSerializer(serializers.Serializer):
    offering_uuid = serializers.CharField()
    type = serializers.CharField()
    name = serializers.CharField()


class OfferingMergeSuggestedMappingSerializer(serializers.Serializer):
    plan_mapping = serializers.DictField(
        child=serializers.CharField(),
        help_text="Source plan UUID to the target plan with the same name.",
    )
    component_mapping = serializers.DictField(
        child=serializers.DictField(child=serializers.CharField()),
        help_text="Per source offering UUID: source component type to the target "
        "component of the same type, else the same name.",
    )
    unmatched_plans = OfferingMergeUnmatchedPlanSerializer(many=True)
    unmatched_components = OfferingMergeUnmatchedComponentSerializer(many=True)


class MaintenanceReservationSerializer(serializers.Serializer):
    name = serializers.CharField(help_text="Slurm reservation name to use.")
    maintenance_uuid = serializers.UUIDField()
    maintenance_name = serializers.CharField()
    state = serializers.CharField()
    impact_level = serializers.CharField()
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    partitions = serializers.ListField(
        child=serializers.CharField(),
        help_text="Partitions to reserve; empty means all nodes.",
    )
    flags = serializers.ListField(child=serializers.CharField())


class MaintenanceReservationListSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(
        help_text="Maintenance sync is enabled for the offering."
    )
    prefix = serializers.CharField(
        help_text="Reservations with this name prefix are Waldur's to manage."
    )
    reservations = MaintenanceReservationSerializer(many=True)


class SiteMaintenanceReservationSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=200)
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    partitions = serializers.ListField(
        child=serializers.CharField(max_length=100),
        required=False,
        default=list,
        help_text="Affected partitions; empty means the whole cluster.",
    )
    node_list = serializers.CharField(required=False, allow_blank=True, default="")
    flags = serializers.ListField(
        child=serializers.CharField(max_length=50), required=False, default=list
    )

    def validate(self, attrs):
        if attrs["end"] <= attrs["start"]:
            raise serializers.ValidationError({"end": "Must be after start."})
        attrs["flags"] = tuple(attrs["flags"])
        return attrs


class MaintenanceReservationImportSerializer(serializers.Serializer):
    reservations = SiteMaintenanceReservationSerializer(many=True, max_length=500)


class MaintenanceReservationImportResultSerializer(serializers.Serializer):
    created = serializers.ListField(child=serializers.CharField())
    updated = serializers.ListField(child=serializers.CharField())
    unchanged = serializers.ListField(child=serializers.CharField())
    skipped = serializers.ListField(child=serializers.CharField())


# --- S3 bucket browser ------------------------------------------------------


class S3QuotaLimitSerializer(serializers.Serializer):
    max_size_bytes = serializers.IntegerField(allow_null=True)
    max_objects = serializers.IntegerField(allow_null=True)


class S3QuotasSerializer(serializers.Serializer):
    scope = serializers.ChoiceField(
        choices=["account", "user"],
        help_text="What the total limit applies to: the RGW account (account "
        "mode) or the S3 user.",
    )
    total = S3QuotaLimitSerializer(
        allow_null=True, help_text="Limit across all buckets; null when unlimited."
    )
    per_bucket = S3QuotaLimitSerializer(
        allow_null=True, help_text="Limit on each bucket; null when unlimited."
    )


class S3BrowserCapabilitiesSerializer(serializers.Serializer):
    flavor = serializers.ChoiceField(choices=S3BrowserFlavors.CHOICES)
    bucket_stats = serializers.BooleanField(
        help_text="Buckets carry an object count and bytes used."
    )
    bucket_parts = serializers.ListField(
        child=serializers.CharField(),
        help_text="Bucket details the gateway implements; others are always null.",
    )
    object_parts = serializers.ListField(
        child=serializers.CharField(),
        help_text="Object details (acl, tags, versions) the gateway implements.",
    )


class S3BrowserInfoSerializer(serializers.Serializer):
    endpoint = serializers.CharField()
    region = serializers.CharField()
    access_key = serializers.CharField(
        help_text="The key's access key id, for client instructions; never the secret."
    )
    max_upload_size = serializers.IntegerField(
        help_text="Largest file, in bytes, that upload accepts; larger ones need an S3 client."
    )
    quotas = S3QuotasSerializer(
        help_text="Quotas as the provider's site agent last published them."
    )
    capabilities = S3BrowserCapabilitiesSerializer(
        help_text="What the offering's S3 flavor lets the browser show."
    )


class S3BucketSerializer(serializers.Serializer):
    name = serializers.CharField()
    created = serializers.DateTimeField(allow_null=True)
    objects = serializers.IntegerField(
        allow_null=True, help_text="Null when the gateway reports no statistics."
    )
    size_bytes = serializers.IntegerField(
        allow_null=True, help_text="Null when the gateway reports no statistics."
    )
    versioning = serializers.ChoiceField(
        choices=S3VersioningStatuses.CHOICES, allow_null=True
    )
    is_public = serializers.BooleanField(
        allow_null=True,
        help_text="Readable by anyone through an ACL grant or a public policy; "
        "null when the gateway would not say.",
    )


class S3BucketDetailsQuerySerializer(serializers.Serializer):
    bucket = serializers.CharField(max_length=255)


class S3VersioningSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=S3VersioningStatuses.CHOICES)
    mfa_delete = serializers.BooleanField()


class S3ObjectLockSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()
    mode = serializers.CharField(allow_blank=True)
    days = serializers.IntegerField(allow_null=True)
    years = serializers.IntegerField(allow_null=True)


class S3GrantSerializer(serializers.Serializer):
    type = serializers.CharField(allow_blank=True)
    grantee = serializers.CharField(allow_blank=True)
    display_name = serializers.CharField(allow_blank=True)
    group = serializers.ChoiceField(
        choices=["all_users", "authenticated_users"],
        allow_null=True,
        help_text="Set when the grant is to a public group.",
    )
    permission = serializers.CharField(allow_blank=True)


class S3AclSerializer(serializers.Serializer):
    owner = serializers.CharField(allow_blank=True)
    grants = S3GrantSerializer(many=True)


class S3PublicAccessBlockSerializer(serializers.Serializer):
    block_public_acls = serializers.BooleanField()
    ignore_public_acls = serializers.BooleanField()
    block_public_policy = serializers.BooleanField()
    restrict_public_buckets = serializers.BooleanField()


class S3LifecycleRuleSerializer(serializers.Serializer):
    id = serializers.CharField(allow_blank=True)
    enabled = serializers.BooleanField()
    prefix = serializers.CharField(allow_blank=True)
    expiration_days = serializers.IntegerField(allow_null=True)
    noncurrent_expiration_days = serializers.IntegerField(allow_null=True)
    abort_multipart_days = serializers.IntegerField(allow_null=True)
    transitions = serializers.IntegerField()


class S3CorsRuleSerializer(serializers.Serializer):
    allowed_origins = serializers.ListField(child=serializers.CharField())
    allowed_methods = serializers.ListField(child=serializers.CharField())


class S3TagSerializer(serializers.Serializer):
    key = serializers.CharField(allow_blank=True)
    value = serializers.CharField(allow_blank=True)


class S3BucketDetailsSerializer(serializers.Serializer):
    """A bucket's configuration as its own key reads it. A part that is null
    is not configured, unless it is listed in ``unavailable``."""

    bucket = serializers.CharField()
    objects = serializers.IntegerField(allow_null=True)
    size_bytes = serializers.IntegerField(allow_null=True)
    location = serializers.CharField(allow_null=True, allow_blank=True)
    versioning = S3VersioningSerializer(allow_null=True)
    object_lock = S3ObjectLockSerializer(allow_null=True)
    acl = S3AclSerializer(allow_null=True)
    policy = serializers.CharField(
        allow_null=True, allow_blank=True, help_text="The bucket policy as JSON."
    )
    policy_public = serializers.BooleanField(allow_null=True)
    public_access_block = S3PublicAccessBlockSerializer(allow_null=True)
    lifecycle_rules = S3LifecycleRuleSerializer(many=True, allow_null=True)
    encryption = serializers.CharField(
        allow_null=True,
        allow_blank=True,
        help_text="Default server-side encryption algorithm.",
    )
    cors_rules = S3CorsRuleSerializer(many=True, allow_null=True)
    tags = S3TagSerializer(many=True, allow_null=True)
    public_acl_groups = serializers.ListField(child=serializers.CharField())
    is_public = serializers.BooleanField(
        help_text="Readable by anyone: through an ACL grant to a public group, "
        "or a policy the gateway reports as public."
    )
    unavailable = serializers.ListField(
        child=serializers.CharField(),
        help_text="Parts the gateway refused or does not implement.",
    )


class S3ObjectSerializer(serializers.Serializer):
    key = serializers.CharField()
    size = serializers.IntegerField()
    modified = serializers.DateTimeField(allow_null=True)
    etag = serializers.CharField(allow_blank=True)
    storage_class = serializers.CharField()


class S3ObjectListQuerySerializer(serializers.Serializer):
    bucket = serializers.CharField()
    prefix = serializers.CharField(
        required=False, allow_blank=True, default="", trim_whitespace=False
    )
    continuation_token = serializers.CharField(
        required=False, allow_blank=True, default="", trim_whitespace=False
    )
    page_size = serializers.IntegerField(
        required=False, min_value=1, max_value=1000, default=200
    )


class S3ObjectListSerializer(serializers.Serializer):
    bucket = serializers.CharField()
    prefix = serializers.CharField(allow_blank=True)
    folders = serializers.ListField(child=serializers.CharField())
    objects = S3ObjectSerializer(many=True)
    next_continuation_token = serializers.CharField(allow_blank=True)
    is_truncated = serializers.BooleanField()


class S3ObjectDetailsQuerySerializer(serializers.Serializer):
    bucket = serializers.CharField(max_length=255)
    # Keys are exact: S3 allows leading and trailing spaces.
    key = serializers.CharField(max_length=1024, trim_whitespace=False)


class S3MetadataEntrySerializer(serializers.Serializer):
    key = serializers.CharField(allow_blank=True)
    value = serializers.CharField(allow_blank=True)


class S3ObjectDetailsSerializer(serializers.Serializer):
    """One object as its key reads it. A part listed in ``unavailable`` was
    refused by the gateway; the rest still answers."""

    bucket = serializers.CharField()
    key = serializers.CharField()
    size = serializers.IntegerField()
    modified = serializers.DateTimeField(allow_null=True)
    etag = serializers.CharField(allow_blank=True)
    multipart_parts = serializers.IntegerField(
        allow_null=True, help_text="Part count when uploaded in parts."
    )
    content_type = serializers.CharField(allow_blank=True)
    content_encoding = serializers.CharField(allow_blank=True)
    content_disposition = serializers.CharField(allow_blank=True)
    cache_control = serializers.CharField(allow_blank=True)
    storage_class = serializers.CharField()
    version_id = serializers.CharField(allow_blank=True)
    encryption = serializers.CharField(
        allow_blank=True, help_text="Server-side encryption algorithm."
    )
    metadata = S3MetadataEntrySerializer(
        many=True, help_text="User metadata (x-amz-meta-*)."
    )
    lock_mode = serializers.CharField(allow_blank=True)
    retain_until = serializers.DateTimeField(allow_null=True)
    legal_hold = serializers.BooleanField()
    acl = S3AclSerializer(allow_null=True)
    is_public = serializers.BooleanField(allow_null=True)
    tags = S3TagSerializer(many=True, allow_null=True)
    versions = serializers.IntegerField(allow_null=True)
    delete_markers = serializers.IntegerField(allow_null=True)
    versions_truncated = serializers.BooleanField(
        help_text="More versions exist than were counted."
    )
    unavailable = serializers.ListField(child=serializers.CharField())


class S3BucketRequestSerializer(serializers.Serializer):
    bucket = serializers.CharField(max_length=255)


class S3ObjectRequestSerializer(serializers.Serializer):
    bucket = serializers.CharField(max_length=255)
    # Keys are exact: S3 allows leading and trailing spaces.
    key = serializers.CharField(max_length=1024, trim_whitespace=False)


class S3DownloadUrlSerializer(serializers.Serializer):
    url = serializers.URLField()
    expires_in = serializers.IntegerField()
    size = serializers.IntegerField()


class S3DeleteObjectsRequestSerializer(serializers.Serializer):
    bucket = serializers.CharField(max_length=255)
    keys = serializers.ListField(
        child=serializers.CharField(max_length=1024, trim_whitespace=False),
        required=False,
        max_length=10000,
        help_text="Objects to delete. Give either keys or prefix.",
    )
    prefix = serializers.CharField(
        max_length=1024,
        required=False,
        trim_whitespace=False,
        help_text="Delete everything under this prefix, up to 10000 objects per call.",
    )

    def validate(self, attrs):
        if bool(attrs.get("keys")) == bool(attrs.get("prefix")):
            raise serializers.ValidationError(_("Give either keys or prefix."))
        return attrs


class S3DeleteErrorSerializer(serializers.Serializer):
    key = serializers.CharField(allow_null=True)
    code = serializers.CharField(allow_null=True)
    detail = serializers.CharField(allow_null=True)


class S3DeleteObjectsResultSerializer(serializers.Serializer):
    deleted = serializers.IntegerField()
    errors = S3DeleteErrorSerializer(many=True)
    remaining = serializers.BooleanField(
        help_text="More objects remain under the prefix; repeat the request."
    )


class S3UploadRequestSerializer(serializers.Serializer):
    bucket = serializers.CharField(max_length=255)
    # Keys are exact: S3 allows leading and trailing spaces.
    key = serializers.CharField(max_length=1024, trim_whitespace=False)
    file = serializers.FileField()
    overwrite = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Replace a file of the same name. Without it, an existing "
        "file is refused with 409 ObjectExists.",
    )


class OrderFlowQuerySerializer(serializers.Serializer):
    order_kind = serializers.ChoiceField(
        choices=[kind.key for kind in order_flow_description.ORDER_KINDS],
        default="create",
        help_text="The kind of order to describe.",
    )
    orderer = serializers.ChoiceField(
        choices=list(order_flow_description.ORDERER_KINDS),
        default=order_flow_description.ORDERER_ANY,
        help_text="Who places the order. `any` draws every branch; `role` needs "
        "`role`.",
    )
    role = serializers.CharField(
        required=False,
        help_text="Name of a project or organization role the orderer holds.",
    )
    with_stats = serializers.BooleanField(
        default=False,
        help_text="Add order counts per state and step durations.",
    )

    def validate(self, attrs):
        offering = self.context["offering"]
        orderer = attrs["orderer"]
        if orderer not in order_flow_description.orderer_kinds():
            raise serializers.ValidationError(
                {"orderer": _("This orderer is not available on this deployment.")}
            )
        if orderer == order_flow_description.ORDERER_ROLE:
            role = attrs.get("role")
            if (
                not role
                or not order_flow_description.orderer_roles(offering)
                .filter(name=role)
                .exists()
            ):
                raise serializers.ValidationError(
                    {
                        "role": _(
                            "Name a project or organization role that may "
                            "order this offering."
                        )
                    }
                )
        return attrs


class OrderFlowSourceSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=[
            "plugin_option",
            "offering",
            "constance",
            "project",
            "orderer",
            "order",
            "role",
            "engine",
        ],
        help_text="Where the input lives. Only plugin_option and offering "
        "belong to the provider.",
    )
    field = serializers.CharField()
    editable = serializers.BooleanField(
        help_text="Whether the offering's provider can change it."
    )
    value = serializers.JSONField(
        allow_null=True, help_text="Current value, for settings that have one."
    )


class OrderFlowRuleSerializer(serializers.Serializer):
    key = serializers.CharField()
    text = serializers.CharField()
    holds = serializers.BooleanField(
        allow_null=True, help_text="Null: depends on the order."
    )
    skips = serializers.BooleanField(
        allow_null=True,
        help_text="When the rule holds, whether the step is skipped. Null when "
        "the rule does not hold or the outcome depends on the order.",
    )
    reached = serializers.BooleanField(
        help_text="False when an earlier rule always decides first."
    )
    sources = OrderFlowSourceSerializer(many=True)


class OrderFlowStepSerializer(serializers.Serializer):
    key = serializers.ChoiceField(choices=list(OrderFlowChoices.STEPS))
    label = serializers.CharField()
    actor = serializers.ChoiceField(choices=list(OrderFlowChoices.ACTORS))
    status = serializers.ChoiceField(choices=["runs", "skipped", "conditional"])
    summary = serializers.CharField()
    rules = OrderFlowRuleSerializer(many=True)
    sources = OrderFlowSourceSerializer(many=True)
    notes = serializers.ListField(child=serializers.CharField())
    can_reject = serializers.BooleanField()
    mode = serializers.ChoiceField(
        choices=["sync", "callback"],
        allow_null=True,
        help_text="Execution only: done when processing returns, or when "
        "something outside Waldur reports back.",
    )


class OrderFlowCheckSerializer(serializers.Serializer):
    key = serializers.CharField()
    text = serializers.CharField()
    active = serializers.BooleanField(
        help_text="Whether the check is configured for this offering."
    )
    sources = OrderFlowSourceSerializer(many=True)


class OrderFlowTerminalSerializer(serializers.Serializer):
    key = serializers.ChoiceField(choices=list(OrderFlowChoices.TERMINALS))
    from_steps = serializers.ListField(child=serializers.CharField())
    retry = serializers.BooleanField(
        help_text="Whether an order ending here can be retried."
    )


class OrderFlowOrderKindSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    supported = serializers.BooleanField()
    reason = serializers.CharField(allow_blank=True)
    sources = OrderFlowSourceSerializer(many=True)


class OrderFlowOrdererSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=[
            *order_flow_description.ORDERER_KINDS,
            order_flow_description.ORDERER_SYSTEM,
        ]
    )
    role = serializers.CharField(allow_null=True)
    label = serializers.CharField(allow_blank=True)


class OrderFlowActorSerializer(serializers.Serializer):
    key = serializers.ChoiceField(choices=list(OrderFlowChoices.ACTORS))
    label = serializers.CharField()


class OrderFlowOfferingSerializer(serializers.Serializer):
    uuid = serializers.UUIDField()
    name = serializers.CharField()
    type = serializers.CharField()


class OrderFlowStateCountSerializer(serializers.Serializer):
    state = serializers.CharField()
    count = serializers.IntegerField()


class OrderFlowStepStatSerializer(serializers.Serializer):
    step = serializers.CharField()
    samples = serializers.IntegerField()
    median_seconds = serializers.FloatField(allow_null=True)


class OrderFlowStatsSerializer(serializers.Serializer):
    window_days = serializers.IntegerField()
    states = OrderFlowStateCountSerializer(many=True)
    steps = OrderFlowStepStatSerializer(many=True)


class OrderFlowDescriptionSerializer(serializers.Serializer):
    offering = OrderFlowOfferingSerializer()
    order_kind = serializers.CharField()
    supported = serializers.BooleanField(
        help_text="Whether the offering processes this kind of order at all."
    )
    reason = serializers.CharField(allow_blank=True)
    orderer = OrderFlowOrdererSerializer()
    order_kinds = OrderFlowOrderKindSerializer(many=True)
    orderers = OrderFlowOrdererSerializer(many=True)
    actors = OrderFlowActorSerializer(many=True)
    checks = OrderFlowCheckSerializer(many=True)
    steps = OrderFlowStepSerializer(many=True)
    terminals = OrderFlowTerminalSerializer(many=True)
    stats = OrderFlowStatsSerializer(allow_null=True)


class OfferingTemplateParameterSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    type = serializers.ChoiceField(choices=list(offering_templates.PARAMETER_TYPES))
    required = serializers.BooleanField()
    default = serializers.JSONField(allow_null=True)
    paths = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Dotted paths into the document that the value fills, such as "
            "offering.backend_id; digits address list items."
        ),
    )
    choices = serializers.ListField(
        child=serializers.JSONField(),
        required=False,
        help_text="The values allowed, when the parameter is limited to some.",
    )
    pattern = serializers.CharField(
        required=False,
        help_text="A regular expression a string value must match in full.",
    )


class OfferingTemplateAgentRolesSerializer(serializers.Serializer):
    """The role backends of a site-agent offering created from a template.

    The names are checked as the offering's agent configuration is: against
    the plugin catalogue, or custom_backends for a plugin of the site's own.
    """

    order_processing_backend = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    membership_sync_backend = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    reporting_backend = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    username_management_backend = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    custom_backends = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        help_text=(
            "Backends of the site's own, not in the plugin catalog, that "
            "the roles may name. Added to the template's."
        ),
    )

    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = sorted(set(data) - set(self.fields))
            if unknown:
                raise serializers.ValidationError(
                    {key: [_("Not a role of the site agent.")] for key in unknown}
                )
        return super().to_internal_value(data)


class OfferingTemplateSerializer(serializers.ModelSerializer):
    """An offering template; non-staff see a published one's public part only."""

    document = serializers.JSONField(
        help_text=(
            "Offering document in the export_offering format, as a mapping or a "
            "YAML string, with agent_configuration and parameters. It may not "
            "hold secret_options, organization groups, screenshots, files, a "
            "customer, resources or people. Non-staff see only the offering's "
            "name, description and type, its components, plans and parameters."
        ),
    )
    parameters = serializers.SerializerMethodField()
    agent_roles = serializers.SerializerMethodField(
        help_text=(
            "The site agent's role backends and custom backends the document "
            "names: what an offering created from the template starts with. "
            "Shown to everyone who sees the template, unlike the rest of its "
            "agent configuration."
        )
    )
    configuration_findings = serializers.SerializerMethodField(
        help_text=(
            "What the site-agent consistency rules find in the document. Paths "
            "a parameter fills are skipped. Staff only."
        )
    )
    created_by = serializers.SlugRelatedField(
        slug_field="uuid", read_only=True, allow_null=True
    )

    class Meta:
        model = models.OfferingTemplate
        fields = (
            "uuid",
            "url",
            "name",
            "description",
            "offering_type",
            "document",
            "parameters",
            "agent_roles",
            "configuration_findings",
            "schema_version",
            "version",
            "is_published",
            "created_by",
            "created",
            "modified",
        )
        read_only_fields = (
            "uuid",
            "url",
            "schema_version",
            "version",
            "created",
            "modified",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-offering-template-detail",
            },
            "offering_type": {
                "help_text": "Offering type the template creates; only Marketplace.SiteAgent for now."
            },
        }

    def get_fields(self):
        fields = super().get_fields()
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields
        request = self.context.get("request")
        if request is None or not has_staff_access(request):
            fields.pop("created_by", None)
            fields.pop("configuration_findings", None)
        return fields

    @extend_schema_field(OfferingTemplateParameterSerializer(many=True))
    def get_parameters(self, template):
        return (template.document or {}).get(offering_templates.PARAMETERS_KEY) or []

    @extend_schema_field(OfferingTemplateAgentRolesSerializer())
    def get_agent_roles(self, template):
        configuration = (template.document or {}).get("agent_configuration") or {}
        return {
            key: configuration[key]
            for key in (*site_agent_configuration.ROLE_FIELDS, "custom_backends")
            if configuration.get(key)
        }

    @extend_schema_field(OfferingConfigurationFindingSerializer(many=True))
    def get_configuration_findings(self, template):
        return consistency.check_document(template.document or {})

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request is None or not has_staff_access(request):
            data["document"] = offering_templates.public_document(
                instance.document or {}
            )
        return data

    def validate_document(self, value):
        # Refuses YAML anchors and aliases, which would expand on save.
        return yaml_utils.load_document(
            value,
            offering_templates.DOCUMENT_MAX_BYTES,
            offering_templates.DOCUMENT_NAME,
        )

    def validate(self, attrs):
        offering_type = attrs.get("offering_type") or (
            self.instance.offering_type if self.instance else None
        )
        if offering_type:
            attrs["offering_type"] = normalize_offering_type(offering_type)
        document = attrs.get("document")
        if document is None and "offering_type" in attrs and self.instance:
            document = self.instance.document
        if document is not None:
            try:
                document = offering_templates.check_document(
                    document, attrs.get("offering_type") or ""
                )
            except serializers.ValidationError as e:
                if isinstance(e.detail, dict) and set(e.detail) == {"offering_type"}:
                    raise
                raise serializers.ValidationError({"document": e.detail})
            attrs["document"] = document
            attrs["schema_version"] = document["schema_version"]
        return attrs


class OfferingTemplateVersionSerializer(serializers.ModelSerializer):
    created_by = serializers.SlugRelatedField(
        slug_field="uuid", read_only=True, allow_null=True
    )

    class Meta:
        model = models.OfferingTemplateVersion
        fields = ("number", "document", "document_hash", "created_by", "created")
        read_only_fields = fields


class OfferingTemplatePresetSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    offering_type = serializers.CharField()
    parameters = OfferingTemplateParameterSerializer(many=True)
    name_taken = serializers.BooleanField(
        help_text=(
            "An offering template already holds the name this preset would be "
            "loaded under: rename or delete it to load the preset."
        )
    )


class LoadOfferingTemplatePresetSerializer(serializers.Serializer):
    presets = serializers.ListField(
        child=serializers.CharField(),
        allow_empty=False,
        help_text="Keys of the presets to load, as the presets action lists them.",
    )
    publish = serializers.BooleanField(
        default=False,
        help_text="Publish the templates created, so offering creators see them.",
    )

    def validate_presets(self, value):
        unknown = sorted(set(value) - set(offering_templates.names()))
        if unknown:
            raise serializers.ValidationError(
                _("Unknown presets: %s.") % ", ".join(unknown)
            )
        return list(dict.fromkeys(value))


class LoadOfferingTemplatePresetResponseSerializer(serializers.Serializer):
    created = serializers.IntegerField()
    created_names = serializers.ListField(child=serializers.CharField())


class OfferingTemplateCreateOfferingSerializer(serializers.Serializer):
    customer = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Customer.objects.all(),
        help_text="The organization the offering is created for.",
    )
    category = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.Category.objects.all(),
        help_text="The category the offering is listed in.",
    )
    name = serializers.CharField(
        max_length=models.Offering._meta.get_field("name").max_length,
        help_text="Name of the new offering.",
    )
    parameters = serializers.DictField(
        required=False,
        default=dict,
        help_text=(
            "A value for each of the template's parameters, by key. A "
            "parameter left out takes its default."
        ),
    )
    agent_roles = OfferingTemplateAgentRolesSerializer(
        required=False,
        help_text=(
            "Backends for the site agent's roles, replacing the template's. A "
            "role left out keeps the template's backend; a blank one names "
            "none."
        ),
    )
    backend_settings = serializers.DictField(
        required=False,
        help_text=(
            "Backend settings of the site agent, by name, over the template's: "
            "what the chosen role backends need that the template does not "
            "set. A nested mapping is merged key by key. Checked as the "
            "agent configuration's backend_settings; secrets are refused, "
            "they stay in the agent configuration file on the agent host. "
            "Site agent templates only."
        ),
    )
    dry_run = serializers.BooleanField(
        default=False,
        help_text=(
            "Check everything and report what would be created, creating nothing."
        ),
    )

    def validate_backend_settings(self, value):
        # The message names the setting, never its value.
        secrets = site_agent_configuration.find_secret_settings(value)
        if secrets:
            raise serializers.ValidationError(
                {
                    path: [
                        _(
                            "This is a secret, or is named like one. Keep it in "
                            "the agent configuration file on the agent host; "
                            "Waldur does not store it."
                        )
                    ]
                    for path in secrets
                }
            )
        return value


class OfferingTemplateCreateOfferingResponseSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField()
    offering_uuid = serializers.UUIDField(
        allow_null=True, help_text="The new offering; null on a dry run."
    )
    offering_name = serializers.CharField()
    template_version = serializers.IntegerField()
    parameters = serializers.DictField(
        help_text="The value of every parameter, defaults included."
    )
    document = serializers.JSONField(
        help_text=(
            "The template's document with the parameters filled in: what the "
            "offering is created from, in the import_offering format. Its "
            "agent_configuration is left out for who may not see the "
            "organization's integration settings."
        )
    )
    warnings = serializers.ListField(
        child=serializers.CharField(),
        help_text="What the import of the document reported.",
    )
    findings = OfferingConfigurationFindingSerializer(
        many=True,
        help_text=(
            "What the site-agent consistency rules find in the filled-in "
            "document, errors first. A create with an error is refused."
        ),
    )


class OfferingTemplateDifferenceSerializer(serializers.Serializer):
    path = serializers.CharField(
        help_text=(
            "Where the offering differs, such as components[cpu].unit_factor: "
            "list items are named by their type, name or version."
        )
    )
    template = serializers.JSONField(
        allow_null=True, help_text="What the template sets; null when it has none."
    )
    offering = serializers.JSONField(
        allow_null=True, help_text="What the offering has; null when it has none."
    )


class OfferingTemplateDiffSerializer(serializers.Serializer):
    template_uuid = serializers.UUIDField()
    template_name = serializers.CharField()
    template_version = serializers.IntegerField(
        help_text="The version the offering was created from."
    )
    latest_version = serializers.IntegerField(
        allow_null=True,
        help_text="The template's latest version; null for who may not see the "
        "template, as it is unpublished.",
    )
    created_version_differences = OfferingTemplateDifferenceSerializer(
        many=True,
        help_text="Differences from the version the offering was created from.",
    )
    latest_version_differences = OfferingTemplateDifferenceSerializer(
        many=True,
        allow_null=True,
        help_text="Differences from the latest version; null with latest_version.",
    )


class OfferingSaveAsTemplateSerializer(serializers.Serializer):
    name = serializers.CharField(
        max_length=models.OfferingTemplate._meta.get_field("name").max_length,
        required=False,
        allow_blank=False,
        help_text="Name of the template. Defaults to the offering's name.",
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Description of the template. Defaults to the offering's.",
    )
