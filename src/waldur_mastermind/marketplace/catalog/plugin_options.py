"""Core catalog ``plugin_options`` Value Objects."""

from __future__ import annotations

from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from waldur_mastermind.marketplace.enums import (
    AccountScopes,
    ReleaseStabilities,
    ReleaseUpgradePolicies,
    ResourceAction,
)
from waldur_mastermind.marketplace.plugin_options import PluginOptions, option
from waldur_mastermind.marketplace.shared.validators import validate_posix_path
from waldur_mastermind.marketplace.utils import UsernameGenerationPolicy


def _validate_homedir_prefix(value: str) -> None:
    # Concatenated with the username into each account's homeDir and synced
    # to GLAuth/LDAP, so it must be a safe absolute path (no traversal).
    validate_posix_path(value, "Home directory prefix")


def _validate_login_shell(value: str) -> None:
    # Assigned as each account's loginShell and synced to GLAuth/LDAP, so it
    # must be a safe absolute path (same rule as the per-user override).
    validate_posix_path(value, "Login shell")


def _validate_disabled_resource_actions(value: list[str]) -> None:
    valid_actions = [choice[0] for choice in ResourceAction.CHOICES]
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
