from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from waldur_core.core.typed_options import EMPTY_MAPPING, option
from waldur_mastermind.marketplace.enums import PosixIdSources
from waldur_mastermind.marketplace.plugin_options import PluginOptions
from waldur_mastermind.marketplace.secret_options import SecretOptions


@dataclass(frozen=True)
class GLAuthPluginOptions(PluginOptions):
    enable_posix_account: bool = option(
        default=True,
        api_default=True,
        help_text=(
            "Manage a POSIX/LDAP account (UID, GID, home directory, login "
            "shell and GLAuth exposure) for this offering's users. Disable for "
            "offerings that only need a username."
        ),
    )
    resource_role_map: Mapping[str, str] = option(
        default=EMPTY_MAPPING,
        api_default=dict,
        help_text=(
            "Mapping of Waldur role names (on Resource scope) to "
            "emitted role tokens used in group name rendering. Roles "
            "outside the map are skipped. Example: "
            '{"PI": "admin", "Member": "member"}.'
        ),
    )
    resource_project_role_map: Mapping[str, str] = option(
        default=EMPTY_MAPPING,
        api_default=dict,
        help_text=(
            "Mapping of Waldur role names (on ResourceProject scope) to "
            "emitted role tokens. Same semantics as resource_role_map."
        ),
    )
    resource_role_group_template: str = option(
        default="${resource_slug}_${role_name}",
        api_default="${resource_slug}_${role_name}",
        help_text=(
            "string.Template for resource-scope role group names. "
            "Variables: ${role_name}, ${resource_slug}, ${customer_slug}, ${project_slug}."
        ),
    )
    resource_project_role_group_template: str = option(
        default="${resource_slug}_${rp_uuid_short}_${role_name}",
        api_default="${resource_slug}_${rp_uuid_short}_${role_name}",
        help_text=(
            "string.Template for resource-project-scope role group "
            "names. Adds ${rp_uuid}, ${rp_uuid_short}, ${project_name} "
            "to the variables available for resource-scope templates."
        ),
    )
    uid_source: PosixIdSources = option(
        default=PosixIdSources.POOL,
        api_default=PosixIdSources.POOL.value,
        help_text=(
            "Where each offering user's UID comes from: allocated from the "
            "POSIX ID pool (default), or taken from the user's uid_number "
            "attribute (e.g. an OIDC claim). Pair 'user_attribute' with a "
            "GID-only pool to avoid UID collisions."
        ),
    )
    gid_source: PosixIdSources = option(
        default=PosixIdSources.POOL,
        api_default=PosixIdSources.POOL.value,
        help_text=(
            "Where each offering user's primary GID comes from: the POSIX ID "
            "pool (default), or the user's primary_gid attribute."
        ),
    )
    emit_display_name: bool = option(
        default=False,
        api_default=False,
        help_text=(
            "Emit the user's full name as a GLAuth displayName custom "
            "attribute (rendered to LDAP displayName)."
        ),
    )
    emit_waldur_username: bool = option(
        default=False,
        api_default=False,
        help_text=(
            "Emit the Waldur username as a GLAuth waldurUsername custom "
            "attribute, alongside the generated POSIX login name."
        ),
    )


@dataclass(frozen=True, repr=False)
class GLAuthSecretOptions(SecretOptions):
    shared_user_password: str | None = option(
        help_text="GLAuth shared user password",
    )
