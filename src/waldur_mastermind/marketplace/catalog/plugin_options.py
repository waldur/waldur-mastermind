"""Core catalog ``plugin_options`` Value Objects."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from waldur_core.core import validators as core_validators
from waldur_core.core.typed_options import option
from waldur_mastermind.marketplace.enums import (
    RESOURCE_SLUG_MAX_LENGTH,
    AccountScopes,
    LimitDecreasePolicies,
    ReleaseStabilities,
    ReleaseUpgradePolicies,
    RenewalLimitDecreasePolicies,
    ResourceAction,
    UsageLimitAction,
    UsernameGenerationPolicy,
)
from waldur_mastermind.marketplace.plugin_options import PluginOptions
from waldur_mastermind.marketplace.shared.validators import validate_posix_path


def _validate_homedir_prefix(value: str) -> None:
    # Concatenated with the username into each account's homeDir and synced
    # to GLAuth/LDAP, so it must be a safe absolute path (no traversal).
    validate_posix_path(value, "Home directory prefix")


def _validate_login_shell(value: str) -> None:
    # Assigned as each account's loginShell and synced to GLAuth/LDAP, so it
    # must be a safe absolute path (same rule as the per-user override).
    validate_posix_path(value, "Login shell")


def _validate_disabled_resource_actions(value: list[str]) -> None:
    valid_actions = ResourceAction.values
    for action in value:
        if action not in valid_actions:
            raise ValidationError(
                _("Invalid action: %s. Valid actions are: %s")
                % (action, ", ".join(valid_actions))
            )


@dataclass(frozen=True)
class OfferingResourceDisplayOptions(PluginOptions):
    highlight_backend_id_display: bool = option(
        default=False,
        api_default=False,
        help_text="Defines if backend_id should be shown more prominently by the UI",
    )
    backend_id_display_label: str = option(
        default="Backend ID",
        api_default="Backend ID",
        allow_blank=True,
        help_text="Label used by UI for showing value of the backend_id",
    )
    require_effective_id_for_highlighted_display: bool = option(
        default=False,
        api_default=False,
        help_text="If set to True, highlighted backend ID display is only shown "
        "when the resource has an effective_id.",
    )
    expose_inference_playground: bool = option(
        default=False,
        api_default=False,
        help_text="Show an in-browser inference playground action for resources "
        "of this offering (for offerings whose resources expose an "
        "OpenAI-compatible endpoint).",
    )
    disabled_resource_actions: tuple[str, ...] = option(
        default=(),
        validators=(_validate_disabled_resource_actions,),
        help_text="List of disabled marketplace resource actions for this offering.",
    )
    show_ssh_key_loss_warning: bool = option(
        default=False,
        api_default=False,
        help_text="Show a warning about unrecoverable loss of the SSH "
        "private key on the OpenStack instance order form.",
    )
    hide_api_keys_tab: bool = option(
        default=False,
        help_text="Hide the API keys tab on resources of this offering.",
    )
    display_prepaid_limits_as_total: bool = option(
        default=False,
        help_text="If set to True, the UI shows each prepaid component as the "
        "total for the whole subscription (the monthly amount times the months "
        "ordered) instead of a monthly amount, and the resource's limit_usage "
        "sums its usage over the whole subscription. Ordering and billing do "
        "not change.",
    )
    show_order_period_totals: bool = option(
        default=False,
        help_text="If set to True, the UI can show each limit-based component of "
        "a resource for the whole order period: the usage summed since the "
        "resource was created against the current limit times the months of "
        "the order. Ordering, billing and enforcement do not change.",
    )


@dataclass(frozen=True)
class AccountPluginOptions(PluginOptions):
    """Account settings, set on an offering or on its service provider.

    Offerings carry them in ``plugin_options`` and service providers in
    ``account_options``, under the same keys; this one schema validates both,
    so a setting is declared once and means the same on either. An offering's
    value wins, then its provider's, then the built-in default, and
    ``Offering.account_settings`` reports what each resolves to.

    No field has an ``api_default``: an absent key means "inherit", and a
    declared API default would be written into every record saved through the
    API, shadowing the value it is meant to fall back to. A blank value removes
    the record's own setting.
    """

    account_scope: AccountScopes | None = option(
        allow_blank=True,
        help_text=(
            "Where accounts are held: 'offering' keeps one account per offering "
            "(the historical behavior); 'provider' shares one account per user "
            "across the provider's offerings."
        ),
    )
    username_generation_policy: UsernameGenerationPolicy | None = option(
        allow_blank=True,
        help_text="How the usernames of offering users are generated.",
    )
    username_anonymized_prefix: str | None = option(
        allow_blank=True,
        help_text=(
            "Prefix for anonymized usernames; the name is the prefix followed by "
            "the account's POSIX UID."
        ),
    )
    homedir_prefix: str | None = option(
        allow_blank=True,
        validators=(_validate_homedir_prefix,),
        help_text="Prefix of each account's home directory; the username follows.",
    )
    login_shell: str | None = option(
        allow_blank=True,
        validators=(_validate_login_shell,),
        help_text="Login shell assigned to GLAuth/LDAP accounts.",
    )


@dataclass(frozen=True)
class ProviderAccountOptions(AccountPluginOptions):
    """A service provider's account options: the shared settings plus its own."""

    project_groups_enabled: bool = option(
        default=False,
        help_text=(
            "Give every project with a resource on this provider's offerings one "
            "POSIX group, with a GID from the provider's POSIX ID pool (its group "
            "GID range when set). Turning it on also creates the groups of "
            "projects already using the provider."
        ),
    )


@dataclass(frozen=True)
class ReleasePluginOptions(PluginOptions):
    """Whether an offering publishes releases, and the rules for changing them
    (see catalog.releases)."""

    releases_enabled: bool = option(
        default=False,
        help_text="If set to True, the offering publishes releases: an order may "
        "name one through the offering's release option, and a resource may "
        "move to another under the rules below.",
    )
    release_upgrade_policy: ReleaseUpgradePolicies = option(
        default=ReleaseUpgradePolicies.ANY,
        help_text="Which releases a resource may move to: none; patch, within "
        "its major.minor; minor, within its major version; or any. Any when "
        "omitted.",
    )
    release_allow_downgrade: bool = option(
        default=False,
        help_text="If set to True, a resource may also move to an earlier release.",
    )
    release_minimum_stability: ReleaseStabilities = option(
        default=ReleaseStabilities.STABLE,
        help_text="The least stable release that may be ordered or moved to: "
        "stable, rc, beta or alpha. Stable when omitted.",
    )


@dataclass(frozen=True)
class LifecyclePluginOptions(PluginOptions):
    auto_approve_remote_orders: bool = option(
        default=False,
        help_text="If set to True, an order can be processed without approval",
    )
    resource_expiration_threshold: int = option(
        default=30,
        api_default=30,
        help_text="Resource expiration threshold in days.",
    )
    resource_expiration_reminders: tuple[int, ...] = option(
        default=(),
        max_length=core_validators.MAX_EXPIRATION_REMINDERS,
        allow_empty=True,
        help_text="Days before a resource's end date on which its users are "
        "reminded, by email and on the dashboard. When empty or unset, the email "
        "follows RESOURCE_ENDING_EMAIL_REMINDERS, and goes out 7 days and 1 day "
        "before the end when that is empty too; the dashboard follows "
        "USER_ACTIONS_DEFAULT_EXPIRATION_REMINDERS. Only staff can change it.",
    )
    max_resource_termination_offset_in_days: int | None = option(
        min_value=0,
        help_text="Maximum resource termination offset in days",
    )
    default_resource_termination_offset_in_days: int | None = option(
        min_value=0,
        help_text="If set, it will be used as a default resource termination offset in days",
    )
    is_resource_termination_date_required: bool = option(
        default=False,
        help_text="If set to True, resource termination date is required",
    )
    is_order_start_date_required: bool = option(
        default=False,
        help_text="If set to True, orders for new resources must carry a start date. "
        "Takes effect only when ENABLE_ORDER_START_DATE is enabled.",
    )
    latest_date_for_resource_termination: str | None = option(
        help_text="If set, it will be used as a latest date for resource termination. Format: YYYY-MM-DD",
    )
    auto_approve_in_service_provider_projects: bool = option(
        default=False,
        help_text="Skip approval of public offering belonging to the same organization under which the request is done",
    )
    disable_autoapprove: bool = option(
        default=False,
        help_text="If set to True, orders for this offering will always require manual consumer approval, overriding every other consumer-side auto-approve mechanism (auto_approve_in_service_provider_projects, auto_approve_for_roles, project auto-approval rules, and the ORDER.APPROVE permission). Termination orders, staff users and provider approval are not affected",
    )
    supports_downscaling: bool = option(
        default=False,
        help_text="If set to True, it will be possible to downscale resources",
    )
    supports_pausing: bool = option(
        default=False,
        help_text="If set to True, it will be possible to pause resources",
    )
    disable_grace_period: bool = option(
        default=False,
        help_text="Deprecated. If set to True, and grace_period_days is unset, "
        "this offering's resources ignore the project grace period and are "
        "terminated on the project end date. Prefer grace_period_days: 0. "
        "Only staff can change this option.",
    )
    grace_period_days: int | None = option(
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
    action_on_usage_limit: Literal["pause", "downscale"] | None = option(
        choices=UsageLimitAction.choices,
        allow_blank=True,
        allow_null=True,
        help_text="If set to 'pause' or 'downscale', resources are automatically "
        "paused or downscaled when reported usage in the current period reaches a "
        "component's limit_amount, and the restriction is lifted when usage drops "
        "below the limit again (e.g. a new billing period or a raised limit).",
    )
    minimal_team_count_for_provisioning: int | None = option(
        min_value=1,
        help_text="Minimal team count required for provisioning of resources",
    )
    maximal_resource_count_per_project: int | None = option(
        help_text="Maximal number of offering resources allowed per project",
    )
    unique_resource_per_attribute: str | None = option(
        help_text="Attribute name to enforce uniqueness per value. "
        "E.g., 'storage_data_type' ensures only one resource per storage type per project.",
    )
    required_team_role_for_provisioning: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="Required user role in a project for provisioning of resources",
    )
    restricted_to_roles: tuple[str, ...] = option(
        default=(),
        allow_empty=True,
        help_text="List of project or organization role names (e.g. "
        "'PROJECT.MANAGER') allowed to view and order this offering. When set, the "
        "offering is hidden from the catalog for other users and they cannot create "
        "orders for it. Whether their orders skip consumer review still depends on "
        "the role having the order-approval permission.",
    )
    auto_approve_for_roles: tuple[str, ...] = option(
        default=(),
        allow_empty=True,
        help_text="List of project or organization role names (e.g. "
        "'PROJECT.MANAGER') whose orders skip consumer review for this offering. "
        "The creator must hold the role on the target project or its organization. "
        "Independent of restricted_to_roles (which governs visibility/ordering) and "
        "of the ORDER.APPROVE permission. Provider review and purchase-order "
        "requirements still apply. Only staff can change this option.",
    )
    enable_purchase_order_upload: bool = option(
        default=False,
        help_text="If set to True, users will be able to upload purchase orders.",
    )
    require_purchase_order_upload: bool = option(
        default=False,
        help_text="If set to True, users will be required to upload purchase orders.",
    )
    include_purchase_orders_in_operator_report: bool = option(
        default=False,
        help_text="If set to True, the weekly operator report lists this offering's "
        "orders with a purchase order and attaches the documents. Only staff can "
        "change this option.",
    )
    conceal_billing_data: bool = option(
        default=False,
        help_text="If set to True, pricing and components tab would be concealed.",
    )
    create_orders_on_resource_option_change: bool = option(
        default=False,
        help_text="If set to True, create orders when options of related resources are changed.",
    )
    enable_resource_end_date_change_requests: bool = option(
        default=False,
        help_text="If set to True, users with RESOURCE.REQUEST_END_DATE_CHANGE "
        "and without RESOURCE.SET_END_DATE can request an end date change, and "
        "holders of RESOURCE.SET_END_DATE approve or "
        "reject. Approval writes the date directly; no order is created. "
        "Requests are published as events so an external approval system can "
        "decide instead. Not applicable to prepaid offerings, which extend "
        "through renewal instead.",
    )
    enable_resource_limit_change_requests: bool = option(
        default=False,
        help_text="If set to True, users with RESOURCE.REQUEST_LIMITS_CHANGE who "
        "cannot change resource limits directly (RESOURCE.SET_LIMITS together "
        "with ORDER.CREATE) can request a limit change, and holders of "
        "RESOURCE.SET_LIMITS approve or reject. "
        "Approval submits an update order for the requested limits.",
    )
    enable_membership_sync_status: bool = option(
        default=False,
        help_text=(
            "Enable per-member sync status reporting by the site agent: "
            "team views show whether each role grant has propagated to "
            "the provider backend, and providers can trigger a resync."
        ),
    )
    enable_scim_entitlements: bool = option(
        default=False,
        help_text=(
            "Include this offering in outbound SCIM user entitlement sync. "
            "Login hosts are read from scim_login_nodes. When unset or false, "
            "this offering is not pushed to the remote SCIM service even if "
            "SCIM_MEMBERSHIP_SYNC_ENABLED is on."
        ),
    )
    software_requests_enabled: bool = option(
        default=False,
        help_text=(
            "Let signed-in users request installation of software from the "
            "offering's Software tab. Off when unset."
        ),
    )
    scim_login_nodes: tuple[str, ...] = option(
        default=(),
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
    scim_login_port: int | None = option(
        allow_null=True,
        min_value=1,
        max_value=65535,
        help_text=(
            "SSH port clients should use for every host in scim_login_nodes. "
            "When unset, clients use port 22. Outbound SCIM entitlements "
            "carry the hostname only and ignore this value."
        ),
    )
    enable_resource_access_subnets: bool = option(
        default=False,
        help_text="If set to True, an Access subnets tab is shown on resource "
        "detail pages, letting consumers curate the IPs allowed to reach the "
        "backend entity. The list is advisory data for external firewalls.",
    )
    conceal_subnet_restricted_resources: bool = option(
        default=False,
        help_text="If set to True, a resource of this offering that has access "
        "subnets is hidden from the consumer API unless the caller's IP is in the "
        "resource's allow-list. Staff and support are exempt; resources without "
        "any subnet stay visible.",
    )
    limit_decrease_policy: Literal["credit", "stretch_paid_term"] | None = option(
        choices=LimitDecreasePolicies.choices,
        allow_null=True,
        help_text="What lowering a prepaid limit outside a renewal does with the "
        "value already paid for the rest of the term: 'credit' (the difference is "
        "credited for the calendar months left, a partial month as the fraction of "
        "its own days, default) or 'stretch_paid_term' (nothing is "
        "credited and the end date moves out: the days left x the old limit / "
        "the new limit, from the day the new limits apply, at most by the "
        "components' maximum renewal duration). Staff only.",
    )
    renewal_limit_decrease_policy: Literal["no_credit", "stretch_paid_term"] | None = (
        option(
            choices=RenewalLimitDecreasePolicies.choices,
            allow_null=True,
            help_text="What a renewal that only lowers prepaid limits does with the "
            "value already paid for the rest of the current term: 'no_credit' (the "
            "lower limits apply at once and the extension starts at the current end "
            "date, default) or 'stretch_paid_term' (the value is spread over the "
            "lower limits, so the paid-up period lasts longer, and the extension "
            "starts when it runs out). Neither refunds or credits anything.",
        )
    )
    can_restore_resource: bool = option(
        default=False,
        help_text="If set to True, resource can be restored.",
    )
    enable_provider_consumer_messaging: bool = option(
        default=False,
        help_text="If set to True, service providers can send messages with attachments to consumers on pending orders, and consumers can respond.",
    )
    notify_about_provider_consumer_messages: bool = option(
        default=False,
        help_text="If set to True, send email notifications when providers or consumers exchange messages on pending orders.",
    )
    restrict_deletion_with_active_resources: bool = option(
        default=False,
        help_text="If set to True, offering cannot be deleted while it has non-terminated resources.",
    )
    resource_name_pattern: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="Python format string for generating resource names. "
        "Available variables: {customer_name}, {customer_slug}, {project_name}, {project_slug}, "
        "{offering_name}, {offering_slug}, {plan_name}, {counter}, {attributes[KEY]}.",
    )
    resource_slug_template: str | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="Template for resource slugs, overriding the default 10-character "
        "slugified name. Available variables: {customer_slug}, {project_slug}, "
        "{project_name}, {offering_slug}, {year}, {month}, {counter}, {counter_padded}. "
        "Default: slugified resource name (max 10 characters).",
    )
    resource_slug_max_length: int | None = option(
        allow_null=True,
        min_value=1,
        max_value=RESOURCE_SLUG_MAX_LENGTH,
        help_text="Maximum length of auto-generated resource slugs derived from the "
        "resource name, overriding the default of 10 characters (up to "
        f"{RESOURCE_SLUG_MAX_LENGTH}). Ignored when a resource slug template is set.",
    )
