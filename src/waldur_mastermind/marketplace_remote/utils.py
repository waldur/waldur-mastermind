from __future__ import annotations

# SDK (waldur_api_client) imports are deferred to keep this heavy optional
# backend out of the process startup path — see the "Lazy imports for heavy
# optional backends" section of CLAUDE.md. Runtime-used symbols are imported
# locally inside the functions that use them; annotation-only symbols live in
# the TYPE_CHECKING block below.
import contextlib
import datetime
import io
import logging
import uuid
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

import httpx
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldDoesNotExist
from django.core.files.base import ContentFile, File
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from httpx import TransportError
from rest_framework.exceptions import ValidationError

from waldur_auth_social.const import ProviderChoices
from waldur_core.core.client import (
    ClientValidationError,
    call_remote,
    describe_remote_error,
    fetch_url,
    get_waldur_client,
    remote_call_limits,
    spent_budget,
    sync_all_pages,
)
from waldur_core.core.remote_errors import RemoteCallRefused
from waldur_core.core.utils import get_system_robot, validate_uuid
from waldur_core.media import models as media_models
from waldur_core.media import utils as media_utils
from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.utils import get_permissions
from waldur_core.structure import models as structure_models
from waldur_mastermind.common.utils import price_has_changed
from waldur_mastermind.marketplace import plugins
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.enums import (
    REMOTE_OFFERING,
    OfferingStates,
    OrderStates,
    OrderTypes,
    RemoteResourceSyncStatus,
    ResourceStates,
    expand_offering_types,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.settings_groups import OfferingAccessSettings
from waldur_mastermind.marketplace_remote import models
from waldur_mastermind.marketplace_remote.constants import (
    LOCAL_PLUGIN_OPTIONS,
    OFFERING_COMPONENT_FIELDS,
    OFFERING_FIELDS,
    OFFERING_FILES_LIMITS,
    PLAN_FIELDS,
)
from waldur_mastermind.marketplace_remote.exceptions import (
    RemoteStatusSyncFailed,
    RemoteWaldurError,
)
from waldur_mastermind.marketplace_remote.options import RemoteServiceSecretOptions

if TYPE_CHECKING:
    from waldur_api_client.models.base_public_plan import BasePublicPlan
    from waldur_api_client.models.base_public_plan_prices import BasePublicPlanPrices
    from waldur_api_client.models.base_public_plan_quotas import BasePublicPlanQuotas
    from waldur_api_client.models.offering_component import OfferingComponent
    from waldur_api_client.models.offering_user import OfferingUser
    from waldur_api_client.models.order_details import OrderDetails
    from waldur_api_client.models.project import Project
    from waldur_api_client.models.public_offering_details import PublicOfferingDetails
    from waldur_api_client.models.resource_state import ResourceState
    from waldur_api_client.types import Unset

logger = logging.getLogger(__name__)

# The SDK asks for UUID objects, but only writes them into the URL or the body, so
# the ids are passed as the strings they are stored as: hence the suppressions of
# invalid-argument-type on ``uuid`` and ``user`` below. It also types every field of
# a response as possibly unset, though a remote Waldur always returns the ones that
# are cast here.


class ProjectEndDatePassed(Exception):
    """The local project end date is already past, so the remote project cannot be created.

    Creating a project refuses an end date before today. Copying this project's
    date would only be rejected, and the same call repeats on every sync.
    """


INVALID_RESOURCE_STATES = (
    ResourceStates.CREATING,
    ResourceStates.TERMINATED,
)

# Orders that already tie a project to a remote offering before its resource
# leaves CREATING.
PENDING_REMOTE_ORDER_STATES = (
    OrderStates.PENDING_CONSUMER,
    OrderStates.PENDING_PROVIDER,
    OrderStates.EXECUTING,
)


def get_client_for_offering(offering: catalog_models.Offering):
    remote_secrets = RemoteServiceSecretOptions.of(offering)
    if remote_secrets.api_url is None:
        raise KeyError("api_url")
    if remote_secrets.token is None:
        raise KeyError("token")
    return get_waldur_client(remote_secrets.api_url, remote_secrets.token)


@contextlib.contextmanager
def remote_response_hidden():
    """Re-raise a failed remote call without the remote's response.

    Errors raised inside order processing end up in the order's error_message
    and error_traceback, which the order's users read; the SDK's errors carry
    the remote response body and URL. ``from None`` keeps the original out of
    the traceback too; describe_remote_error logs it.
    """
    from waldur_api_client.errors import UnexpectedStatus

    try:
        yield
    except (UnexpectedStatus, TransportError) as exc:
        raise RemoteWaldurError(describe_remote_error(exc)) from None


def get_remote_user_uuid(client, username: str) -> str:
    from waldur_api_client.api.remote_eduteams import (
        remote_eduteams as get_remote_eduteams_user,
    )
    from waldur_api_client.models.remote_eduteams_request_request import (
        RemoteEduteamsRequestRequest as RemoteEduteamsRequest,
    )

    return get_remote_eduteams_user.sync(
        client=client, body=RemoteEduteamsRequest(cuid=username)
    ).uuid.hex


def get_project_backend_id(project: structure_models.Project):
    return f"{project.customer.uuid}_{project.uuid}"


def extract_fields(fields: Iterable[str], remote_dict: dict):
    extracted_fields = {}
    for field in fields:
        if field in remote_dict:
            extracted_fields[field] = remote_dict[field]
    return extracted_fields


def as_column_decimal(local_object, field: str, remote_value) -> Decimal:
    """
    Read a remote value as the decimal its column would hold.

    The remote API sends decimals as strings, so float() -- what this used to
    do -- differs from the stored value on every single pull
    (float("0.0106") != Decimal("0.0106000000")) and carries binary rounding
    into a column that exists to avoid it.

    Rounding to the column's own precision is what makes the comparison
    stable. Django stores a decimal by quantizing it exactly this way (see
    django.db.backends.utils.format_number), so a difference finer than the
    column is one the database would round away on save -- and the next pull
    would find it again, writing the row forever.

    Raises for a value the column could never hold, so that the caller can
    leave the field alone instead of writing something the database rejects.
    """
    value = Decimal(str(remote_value))
    if not value.is_finite():
        raise ArithmeticError(f'"{remote_value}" is not a finite number')
    decimal_places = local_object._meta.get_field(field).decimal_places
    if decimal_places is None:
        return value
    return value.quantize(Decimal(1).scaleb(-decimal_places))


def pull_fields(fields: Iterable[str], local_object, remote_dict):
    """Copy the ``fields`` that differ from ``remote_dict`` onto
    ``local_object`` and save them; the fields changed."""
    changed_values = pull_values(fields, local_object, remote_dict)
    for field, value in changed_values.items():
        setattr(local_object, field, value)
    if changed_values:
        local_object.save(update_fields=set(changed_values))
    return set(changed_values)


def pull_values(fields: Iterable[str], local_object, remote_dict) -> dict:
    """The ``fields`` of ``remote_dict`` that differ from ``local_object``, by
    name, converted to the local column's type. Nothing is written."""
    changed_values = {}
    for field in fields:
        if field not in remote_dict:
            logger.warning(f'Remote offering does not expose field "{field}"')
            continue
        remote_value = remote_dict[field]
        local_value = getattr(local_object, field)

        if remote_value is None and local_value is not None:
            # The remote cleared the value. Mirror that where the column takes
            # a null -- the four nullable bounds of an offering component are
            # the ones that can arrive this way -- and leave it alone where it
            # does not, since writing a null there only fails on save. Reading
            # it as a number, below, would just report it as unconvertible and
            # keep a value the remote no longer has.
            try:
                nullable = local_object._meta.get_field(field).null
            except FieldDoesNotExist:
                nullable = False
            if not nullable:
                logger.warning(
                    f'Remote value for field "{field}" is null, which the local column does not accept'
                )
                continue
            changed_values[field] = None
            continue

        if isinstance(local_value, Decimal):
            try:
                remote_value = as_column_decimal(local_object, field, remote_value)
            except (ArithmeticError, FieldDoesNotExist, TypeError, ValueError):
                logger.warning(
                    f'Unable to convert remote value "{remote_value}" to decimal for field "{field}"'
                )
                continue
            if remote_value == local_value:
                continue
        elif isinstance(local_value, int | float):
            try:
                remote_value = float(remote_value)
            except (TypeError, ValueError):
                logger.warning(
                    f'Unable to convert remote value "{remote_value}" to float for field "{field}"'
                )
                continue
            if remote_value == local_value:
                continue
        elif remote_value == local_value:
            continue

        changed_values[field] = remote_value
    return changed_values


def keep_local_plugin_options(local_offering, remote_dict: dict) -> dict:
    """Return ``remote_dict`` with the local value of consumer-side plugin options.

    ``plugin_options`` is pulled as a whole, which would otherwise overwrite
    switches this Waldur sets for its own users on every pull.
    """
    remote_options = remote_dict.get("plugin_options")
    if not isinstance(remote_options, dict):
        return remote_dict
    local_options = local_offering.plugin_options or {}
    kept = {
        key: local_options[key] for key in LOCAL_PLUGIN_OPTIONS if key in local_options
    }
    if not kept:
        return remote_dict
    return {**remote_dict, "plugin_options": {**remote_options, **kept}}


def _remote_offering_user_runtime_metadata(
    remote_offering_user: OfferingUser,
) -> dict[str, str]:
    values: dict[str, str] = {}
    if remote_offering_user.runtime_state:
        values["runtime_state"] = remote_offering_user.runtime_state.value
    if isinstance(remote_offering_user.service_provider_comment, str):
        values["service_provider_comment"] = (
            remote_offering_user.service_provider_comment
        )
    if isinstance(remote_offering_user.service_provider_comment_url, str):
        values["service_provider_comment_url"] = (
            remote_offering_user.service_provider_comment_url
        )
    return values


def pull_offering_user_runtime_state_fields(
    local_offering_user,
    remote_offering_user: OfferingUser,
) -> list[str]:
    """Copy runtime metadata from a remote offering user onto the local one."""
    changed_fields = []
    for field, remote_value in _remote_offering_user_runtime_metadata(
        remote_offering_user
    ).items():
        local_value = getattr(local_offering_user, field) or ""
        if remote_value != local_value:
            setattr(local_offering_user, field, remote_value)
            changed_fields.append(field)
    if changed_fields:
        local_offering_user.save(update_fields=changed_fields)
        logger.info(
            "Pulled offering user runtime metadata for %s in offering %s: %s",
            local_offering_user.user.username,
            local_offering_user.offering.uuid.hex,
            ", ".join(changed_fields),
        )
    return changed_fields


def get_remote_offerings_for_project(project: structure_models.Project):
    offering_ids = (
        resources_models.Resource.objects.filter(
            project=project,
            offering__type=REMOTE_OFFERING,
            offering__state=OfferingStates.ACTIVE,
        )
        .exclude(state__in=INVALID_RESOURCE_STATES)
        .values_list("offering", flat=True)
        .distinct()
    )
    return catalog_models.Offering.objects.filter(pk__in=offering_ids)


def get_projects_with_remote_offerings():
    projects_with_offerings = defaultdict(set)
    resource_pairs = (
        resources_models.Resource.objects.filter(offering__type=REMOTE_OFFERING)
        .exclude(state__in=INVALID_RESOURCE_STATES)
        .values("offering", "project")
        .distinct()
    )
    for pair in resource_pairs:
        try:
            project = structure_models.Project.available_objects.get(pk=pair["project"])
        except structure_models.Project.DoesNotExist:
            logger.debug(
                f"Skipping resource from a removed project with PK {pair['project']}"
            )
            continue
        offering = catalog_models.Offering.objects.get(pk=pair["offering"])
        projects_with_offerings[project].add(offering)

    order_pairs = (
        orders_models.Order.objects.filter(
            offering__type=REMOTE_OFFERING,
            state__in=PENDING_REMOTE_ORDER_STATES,
        )
        .values("offering", "project")
        .distinct()
    )
    for pair in order_pairs:
        try:
            project = structure_models.Project.available_objects.get(pk=pair["project"])
        except structure_models.Project.DoesNotExist:
            logger.debug(
                f"Skipping order from a removed project with PK {pair['project']}"
            )
            continue
        offering = catalog_models.Offering.objects.get(pk=pair["offering"])
        projects_with_offerings[project].add(offering)

    return projects_with_offerings


def get_remote_project(
    offering: catalog_models.Offering,
    project: structure_models.Project,
    client=None,
) -> Project | None:
    from waldur_api_client.api.projects import projects_list

    if not client:
        client = get_client_for_offering(offering)
    remote_project_uuid = get_project_backend_id(project)
    remote_projects = projects_list.sync(client=client, backend_id=remote_project_uuid)
    if len(remote_projects) == 0:
        return None
    elif len(remote_projects) == 1:
        return remote_projects[0]
    else:
        raise ValidationError("There are multiple projects in remote Waldur.")


def create_remote_project(
    offering: catalog_models.Offering,
    project: structure_models.Project,
    client=None,
):
    # A project ending today is still accepted. An existing remote project is
    # looked up by get_or_create_remote_project before this runs.
    if project.end_date is not None and project.end_date < timezone.localdate():
        raise ProjectEndDatePassed(
            "Project end date is already past, so the remote project cannot be created."
        )

    from waldur_api_client.api.projects import projects_create
    from waldur_api_client.models.project_request import ProjectRequest

    if not client:
        client = get_client_for_offering(offering)
    remote_customer_uuid = RemoteServiceSecretOptions.of(offering).customer_uuid
    if remote_customer_uuid is None:
        raise KeyError("customer_uuid")
    remote_project_name = f"{project.customer.name} / {project.name}"
    remote_project_uuid = get_project_backend_id(project)
    return projects_create.sync(
        client=client,
        body=ProjectRequest(
            customer=f"{client._base_url}/api/customers/{remote_customer_uuid}/",
            name=remote_project_name,
            backend_id=remote_project_uuid,
            description=project.description,
            end_date=project.end_date,
            # Sent as it is: the SDK takes the plain code as well as its enum.
            oecd_fos_2007_code=project.oecd_fos_2007_code,  # ty: ignore[invalid-argument-type]
            is_industry=project.is_industry,
            type_=f"{client._base_url}/api/project-types/{project.type.uuid.hex}/"
            if project.type
            else None,
        ),
    )


def get_or_create_remote_project(
    offering: catalog_models.Offering,
    project: structure_models.Project,
    client=None,
) -> tuple[Project, bool]:
    remote_project = get_remote_project(offering, project, client)
    if not remote_project:
        remote_project = create_remote_project(offering, project, client)
        return remote_project, True
    else:
        return remote_project, False


def update_remote_project(request: models.ProjectUpdateRequest):
    from waldur_api_client.api.projects import projects_list, projects_partial_update
    from waldur_api_client.models.patched_project_request import PatchedProjectRequest

    client = get_client_for_offering(request.offering)
    remote_project_name = f"{request.project.customer.name} / {request.new_name}"
    remote_project_uuid = get_project_backend_id(request.project)
    remote_projects = projects_list.sync(client=client, backend_id=remote_project_uuid)
    if len(remote_projects) == 1:
        remote_project = remote_projects[0]
        payload: dict[str, Any] = dict(
            name=remote_project_name,
            description=request.new_description,
            end_date=request.new_end_date,
            oecd_fos_2007_code=request.new_oecd_fos_2007_code,
            is_industry=request.new_is_industry,
        )
        if any(getattr(remote_project, key) != value for key, value in payload.items()):
            projects_partial_update.sync(
                client=client,
                # waldur_api_client types uuid as UUID, but accepts str at runtime.
                uuid=cast(uuid.UUID, remote_project.uuid).hex,  # ty: ignore[invalid-argument-type]
                body=PatchedProjectRequest(**payload),
            )


def get_project_role_names() -> set[str]:
    """Names of the roles a project team is made of: the only roles the
    resource team sync pushes."""
    return set(
        Role.objects.filter(
            content_type=ContentType.objects.get_for_model(structure_models.Project)
        ).values_list("name", flat=True)
    )


def project_team_rows(remote_team):
    """The rows of a remote resource team that are project roles. The remote
    Waldur also lists users with a role only on the resource or one of its
    resource projects; those are not synced, so they are left out."""
    names = get_project_role_names()
    return [record for record in remote_team if record.role in names]


def sync_resource_team(resource: resources_models.Resource):
    from waldur_api_client.api.marketplace_resources import (
        marketplace_resources_team_list,
    )

    offering = resource.offering
    client = get_client_for_offering(resource.offering)
    project: structure_models.Project = resource.project
    remote_project, _ = get_or_create_remote_project(offering, project, client)

    remote_team = project_team_rows(
        marketplace_resources_team_list.sync(
            client=client,
            # waldur_api_client types uuid as UUID, but accepts str at runtime.
            uuid=resource.backend_id,  # ty: ignore[invalid-argument-type]
        )
    )
    remote_permissions = {
        (record.username, record.role): record.uuid.hex for record in remote_team
    }

    local_roles = filter_roles_by_remote_consent(
        UserRole.objects.filter(scope=project, is_active=True), offering, project
    )
    local_permissions = {
        (record.user.username, record.role.name): record for record in local_roles
    }

    stale_permissions = set(remote_permissions) - set(local_permissions)

    for username, role_name in stale_permissions:
        user_uuid = remote_permissions[username, role_name]
        remove_project_permission(
            client, cast(uuid.UUID, remote_project.uuid).hex, user_uuid, role_name
        )

    new_and_existing_users = (
        set(local_permissions) | set(remote_permissions)
    ) - stale_permissions

    for username, role_name in new_and_existing_users:
        user_uuid = remote_permissions.get((username, role_name))
        if user_uuid is None:
            user_uuid = get_remote_user_uuid(client, username)

        expiration_time = local_permissions[username, role_name].expiration_time
        create_or_update_project_permission(
            client,
            cast(uuid.UUID, remote_project.uuid).hex,
            user_uuid,
            role_name,
            expiration_time,
        )


def create_or_update_project_permission(
    client,
    remote_project_uuid: str,
    remote_user_uuid: str,
    role_name: str,
    expiration_time: datetime.datetime | None,
):
    from waldur_api_client.api.projects import (
        projects_add_user,
        projects_list_users_list,
        projects_update_user,
    )
    from waldur_api_client.models.user_role_create_request import UserRoleCreateRequest
    from waldur_api_client.models.user_role_update_request import UserRoleUpdateRequest

    permissions = projects_list_users_list.sync(
        client=client,
        # waldur_api_client types uuid as UUID, but accepts str at runtime.
        uuid=remote_project_uuid,  # ty: ignore[invalid-argument-type]
        # waldur_api_client types user as UUID, but accepts str at runtime.
        user=remote_user_uuid,  # ty: ignore[invalid-argument-type]
        # The API also takes the name of a role here.
        role=role_name,  # ty: ignore[invalid-argument-type]
    )
    if not permissions:
        return projects_add_user.sync(
            client=client,
            # waldur_api_client types uuid as UUID, but accepts str at runtime.
            uuid=remote_project_uuid,  # ty: ignore[invalid-argument-type]
            body=UserRoleCreateRequest(
                # waldur_api_client types user as UUID, but accepts str at runtime.
                user=remote_user_uuid,  # ty: ignore[invalid-argument-type]
                role=role_name,
                expiration_time=expiration_time,
            ),
        )
    permission = permissions[0]
    if permission.expiration_time != expiration_time:
        return projects_update_user.sync(
            client=client,
            # waldur_api_client types uuid as UUID, but accepts str at runtime.
            uuid=remote_project_uuid,  # ty: ignore[invalid-argument-type]
            body=UserRoleUpdateRequest(
                # waldur_api_client types user as UUID, but accepts str at runtime.
                user=remote_user_uuid,  # ty: ignore[invalid-argument-type]
                role=role_name,
                expiration_time=expiration_time,
            ),
        )


def remove_project_permission(
    client, remote_project_uuid: str, remote_user_uuid: str, role_name: str
):
    from waldur_api_client.api.projects import (
        projects_delete_user,
        projects_list_users_list,
    )
    from waldur_api_client.models.user_role_delete_request import UserRoleDeleteRequest

    remote_permissions = projects_list_users_list.sync(
        client=client,
        # waldur_api_client types uuid as UUID, but accepts str at runtime.
        uuid=remote_project_uuid,  # ty: ignore[invalid-argument-type]
        # waldur_api_client types user as UUID, but accepts str at runtime.
        user=remote_user_uuid,  # ty: ignore[invalid-argument-type]
        # The API also takes the name of a role here.
        role=role_name,  # ty: ignore[invalid-argument-type]
    )
    if remote_permissions:
        projects_delete_user.sync_detailed(
            client=client,
            # waldur_api_client types uuid as UUID, but accepts str at runtime.
            uuid=remote_project_uuid,  # ty: ignore[invalid-argument-type]
            body=UserRoleDeleteRequest(
                # waldur_api_client types user as UUID, but accepts str at runtime.
                user=remote_user_uuid,  # ty: ignore[invalid-argument-type]
                role=role_name,
            ),
        )
        return True
    return False


def sync_project_permission(
    grant,
    project: structure_models.Project,
    role_name: str,
    user,
    expiration_time: datetime.datetime | None,
):
    from waldur_api_client.errors import UnexpectedStatus

    for offering in get_remote_offerings_for_project(project):
        # A revocation always goes through; a grant only for a user the
        # remote Waldur may receive.
        if grant and not has_remote_consent(user, offering, project):
            logger.info(
                f"Not pushing role {role_name} of user {user.username} on project "
                f"{project} to offering {offering}: Terms of Service not accepted."
            )
            continue

        client = get_client_for_offering(offering)
        try:
            remote_user_uuid = get_remote_user_uuid(client, user.username)

        except (UnexpectedStatus, TransportError) as e:
            logger.debug(
                f"Unable to fetch remote user {user.username} in offering {offering}: {e}"
            )
            continue

        try:
            remote_project, _ = get_or_create_remote_project(offering, project, client)
            remote_project_uuid = cast(uuid.UUID, remote_project.uuid).hex
        except ProjectEndDatePassed as e:
            logger.info(
                "Skipping creation of remote project %s in offering %s: %s",
                project,
                offering,
                e,
            )
            continue
        except (UnexpectedStatus, TransportError) as e:
            logger.debug(
                f"Unable to create remote project {project} in offering {offering}: {e}"
            )
            continue

        if grant:
            try:
                create_or_update_project_permission(
                    client,
                    remote_project_uuid,
                    remote_user_uuid,
                    role_name,
                    expiration_time,
                )
            except (UnexpectedStatus, TransportError) as e:
                logger.debug(
                    f"Unable to create permission for user [{remote_user_uuid}] with role {role_name} (until {expiration_time}) "
                    f"and project [{remote_project_uuid}] in offering [{offering}]: {e}"
                )
        else:
            try:
                remove_project_permission(
                    client, remote_project_uuid, remote_user_uuid, role_name
                )
            except (UnexpectedStatus, TransportError) as e:
                logger.debug(
                    f"Unable to remove permission for user [{remote_user_uuid}] with role {role_name} "
                    f"and project [{remote_project_uuid}] in offering [{offering}]: {e}"
                )


def get_remote_api_url(offering: catalog_models.Offering) -> str:
    return (RemoteServiceSecretOptions.of(offering).api_url or "").rstrip("/")


def get_offerings_sharing_remote_project(
    offering: catalog_models.Offering, project: structure_models.Project
) -> list[catalog_models.Offering]:
    """The remote offerings of ``project`` served by ``offering``'s remote Waldur.

    A project has one remote project per remote Waldur, found there by its
    backend ID, so every remote offering of the project that reaches the same
    Waldur shares that one remote team. ``offering`` itself is always included.
    """
    offering_ids = {offering.id}
    offering_ids.update(
        resources_models.Resource.objects.filter(
            project=project, offering__type=REMOTE_OFFERING
        )
        .exclude(state__in=INVALID_RESOURCE_STATES)
        .values_list("offering_id", flat=True)
    )
    offering_ids.update(
        orders_models.Order.objects.filter(
            project=project,
            offering__type=REMOTE_OFFERING,
            state__in=PENDING_REMOTE_ORDER_STATES,
        ).values_list("offering_id", flat=True)
    )
    api_url = get_remote_api_url(offering)
    return [
        candidate
        for candidate in catalog_models.Offering.objects.filter(id__in=offering_ids)
        if get_remote_api_url(candidate) == api_url
    ]


def get_consent_gated_offerings(
    offering: catalog_models.Offering, project: structure_models.Project
) -> list[catalog_models.Offering]:
    """The offerings whose Terms of Service a user must have accepted to be
    pushed to the remote team of ``project`` behind ``offering``.

    The remote Waldur trusts this one to send only users who accepted the
    terms. As that remote team is shared (see
    ``get_offerings_sharing_remote_project``), a user joins it only after
    accepting the terms of every offering that shares it and enforces them;
    checking each offering alone would let one offering's sync add a user that
    another's removes, on every run.

    A consent stays active until it is revoked: ``revoke_outdated_consents``
    revokes those of an outdated version once the grace period ends. Consent
    changes reach the remote team with the next periodic
    ``sync_remote_project_permissions``, which adds users who accepted the
    terms and removes those who no longer have.
    """
    if not OfferingAccessSettings.load().enforce_user_consent_for_offerings:
        return []
    return [
        candidate
        for candidate in get_offerings_sharing_remote_project(offering, project)
        if candidate.has_terms_of_service()
    ]


def filter_roles_by_remote_consent(
    roles, offering: catalog_models.Offering, project: structure_models.Project
):
    """Drop the ``UserRole`` rows of users that may not be pushed to the
    remote team of ``project`` behind ``offering``."""
    for gated in get_consent_gated_offerings(offering, project):
        roles = roles.filter(user__in=gated.get_active_consents().values("user"))
    return roles


def has_remote_consent(
    user, offering: catalog_models.Offering, project: structure_models.Project
) -> bool:
    """Whether ``user`` may be pushed to the remote team of ``project``
    behind ``offering``."""
    return all(
        gated.get_active_consents().filter(user=user).exists()
        for gated in get_consent_gated_offerings(offering, project)
    )


def push_project_users(
    offering: catalog_models.Offering,
    project: structure_models.Project,
    remote_project_uuid: str,
):
    from waldur_api_client.errors import UnexpectedStatus

    client = get_client_for_offering(offering)

    permissions = collect_local_permissions(offering, project)

    for username, (role_name, expiration_time) in permissions.items():
        try:
            remote_user_uuid = get_remote_user_uuid(client, username)
        except (UnexpectedStatus, TransportError) as e:
            logger.debug(
                f"Unable to fetch remote user {username} in offering {offering}: {e}"
            )
            continue

        try:
            create_or_update_project_permission(
                client,
                remote_project_uuid,
                remote_user_uuid,
                role_name,
                expiration_time,
            )
        except (UnexpectedStatus, TransportError) as e:
            logger.debug(
                f"Unable to create permission for user [{remote_user_uuid}] with role {role_name} "
                f"and project [{remote_project_uuid}] in offering [{offering}]: {e}"
            )


def collect_local_permissions(
    offering: catalog_models.Offering, project: structure_models.Project
) -> dict[str, tuple[str, datetime.datetime | None]]:
    permissions = defaultdict()
    roles = get_permissions(project).filter(
        Q(role__is_system_role=True)
        & (
            Q(user__registration_method=ProviderChoices.EDUTEAMS)
            | Q(user__identity_source=ProviderChoices.EDUTEAMS)
        )
    )
    # Users that may not be pushed are left out, so the periodic sync also
    # removes them from the remote team.
    for permission in filter_roles_by_remote_consent(roles, offering, project):
        permissions[permission.user.username] = (
            permission.role.name,
            permission.expiration_time,
        )
    # Only project-level permissions are synced to remote Waldur instances;
    # organization owners are intentionally not propagated.
    return permissions


def parse_resource_state(serialized_state: str) -> int:
    return {v: k for (k, v) in ResourceStates.choices}[serialized_state]


def parse_order_state(serialized_state: str) -> int:
    return {v: k for (k, v) in OrderStates.choices}[serialized_state]


def parse_order_type(serialized_state: str) -> int:
    return {v: k for (k, v) in OrderTypes.choices}[serialized_state]


def parse_offering_state(serialized_state: str) -> int:
    return {
        state_name: state_id for state_id, state_name in OfferingStates.choices
    }.get(serialized_state, OfferingStates.DRAFT)


def import_order(
    remote_order: OrderDetails,
    project: structure_models.Project,
    resource: resources_models.Resource,
    remote_order_uuid,
):
    remote_order_data = remote_order.to_dict()
    consumer_reviewed_at = None
    if (
        "consumer_reviewed_at" in remote_order_data
        and remote_order_data["consumer_reviewed_at"] is not None
    ):
        consumer_reviewed_at = remote_order_data["consumer_reviewed_at"]
    # A mirror of the remote order, in whatever state it is there.
    return orders_services.record_executed_order(
        project=project,
        offering=resource.offering,
        resource=resource,
        created_by=get_system_robot(),
        created=parse_datetime(remote_order_data["created"]),
        consumer_reviewed_by=get_system_robot(),
        consumer_reviewed_at=consumer_reviewed_at,
        type=parse_order_type(remote_order_data["type"]),
        # NB: As a backend_id of local Order, uuid of a remote Order is used
        backend_id=remote_order_uuid,
        attributes=remote_order_data.get("attributes", {}),
        error_message=remote_order_data.get("error_message", ""),
        error_traceback=remote_order_data.get("error_traceback", ""),
        state=parse_order_state(remote_order_data["state"]),
        provider_reviewed_by=get_system_robot(),
    )


def get_new_order_ids(client, backend_id):
    from waldur_api_client.api.marketplace_orders import marketplace_orders_list
    from waldur_api_client.models.order_details_field_enum import OrderDetailsFieldEnum

    remote_orders = sync_all_pages(
        marketplace_orders_list,
        client=client,
        resource_uuid=backend_id,
        field=[OrderDetailsFieldEnum.UUID],
    )
    local_order_ids = set(
        orders_models.Order.objects.filter(resource__backend_id=backend_id).values_list(
            "backend_id", flat=True
        )
    )
    remote_order_ids = {order.uuid.hex for order in remote_orders}
    return remote_order_ids - local_order_ids


def import_resource_orders(
    resource: resources_models.Resource,
) -> list[orders_models.Order]:
    from waldur_api_client.api.marketplace_orders import marketplace_orders_retrieve

    if not resource.backend_id:
        return []
    client = get_client_for_offering(resource.offering)
    new_order_ids = get_new_order_ids(client, resource.backend_id)
    imported_orders = []
    for order_id in new_order_ids:
        remote_order = marketplace_orders_retrieve.sync(client=client, uuid=order_id)
        local_order = import_order(remote_order, resource.project, resource, order_id)
        imported_orders.append(local_order)
    return imported_orders


def pull_resource_state(local_resource: resources_models.Resource):
    from waldur_api_client.api.marketplace_resources import (
        marketplace_resources_retrieve,
    )

    if not local_resource.backend_id:
        return
    client = get_client_for_offering(local_resource.offering)
    remote_resource = marketplace_resources_retrieve.sync(
        client=client,
        # waldur_api_client types uuid as UUID, but accepts str at runtime.
        uuid=local_resource.backend_id,  # ty: ignore[invalid-argument-type]
    )
    remote_state = parse_resource_state(
        cast("ResourceState", remote_resource.state).value
    )
    if local_resource.state != remote_state:
        resources_services.sync_resource_from_backend(
            resource=local_resource, state=remote_state
        )


def import_offering_components(
    local_offering: catalog_models.Offering,
    remote_components: list[OfferingComponent],
):
    local_components_map = {}
    for remote_component in remote_components:
        local_component, component_created = catalog_services.upsert_mirrored_component(
            offering=local_offering,
            type=cast(str, remote_component.type_),
            fields=extract_fields(
                OFFERING_COMPONENT_FIELDS, remote_component.to_dict()
            ),
        )
        local_components_map[local_component.type] = local_component
        logger.info(
            "Component %s (type: %s) for offering %s has been %s",
            local_component,
            local_component.type,
            local_offering,
            "created" if component_created else "updated",
        )

    return local_components_map


def import_plans(
    local_offering: catalog_models.Offering,
    remote_plans: list[BasePublicPlan],
    local_components_map,
):
    for remote_plan in remote_plans:
        local_plan, _ = catalog_services.upsert_mirrored_plan(
            offering=local_offering,
            backend_id=cast(uuid.UUID, remote_plan.uuid).hex,
            fields=extract_fields(PLAN_FIELDS, remote_plan.to_dict()),
        )
        remote_prices = cast("BasePublicPlanPrices", remote_plan.prices).to_dict()
        remote_quotas = cast("BasePublicPlanQuotas", remote_plan.quotas).to_dict()
        components = set(remote_prices.keys()) | set(remote_quotas.keys())
        for component_type in components:
            remote_price = remote_prices[component_type]
            remote_amount = remote_quotas[component_type]
            plan_component, component_created = (
                catalog_services.get_or_create_mirrored_plan_component(
                    plan=local_plan,
                    component=local_components_map[component_type],
                    price=remote_price,
                    amount=remote_amount,
                )
            )
            if component_created:
                logger.info(
                    "Plan component %s in offering %s has been created",
                    plan_component,
                    local_offering,
                )
                continue

            # The remote API hands prices over as strings, so assigning them
            # unconditionally rewrites the row on every sync -- and logs a
            # price update -- even when the price has not moved. Compare the
            # values as numbers and write only what actually differs.
            changes = {}
            if price_has_changed(plan_component.price, remote_price):
                changes["price"] = remote_price
            if price_has_changed(plan_component.amount, remote_amount):
                changes["amount"] = remote_amount

            if not changes:
                continue

            catalog_services.write_mirrored_fields(row=plan_component, values=changes)
            logger.info(
                "Plan component %s in offering %s has been updated: %s",
                plan_component,
                local_offering,
                ", ".join(changes),
            )


def import_offering_thumbnail(
    local_offering: catalog_models.Offering, thumbnail_url: str | Unset | None
):
    if thumbnail_url:
        try:
            thumbnail_resp = fetch_url(thumbnail_url)
            thumbnail_resp.raise_for_status()
        except httpx.HTTPError as e:
            logger.warning(
                "Failed to download thumbnail for offering %s: %s", local_offering, e
            )
            return
        content = ContentFile(thumbnail_resp.content)
        file_name = local_offering.uuid.hex
        if local_offering.thumbnail:
            file_object = media_models.File.objects.get(
                name=local_offering.thumbnail.name
            )
            local_file_hash = file_object.hash
            remote_file_hash = media_utils.get_image_hash(thumbnail_resp.content)
            if local_file_hash != remote_file_hash:
                catalog_services.store_mirrored_thumbnail(
                    offering=local_offering, file_name=file_name, content=content
                )
            else:
                # The same image: the column is saved as it is.
                catalog_services.write_mirrored_fields(
                    row=local_offering, values={"thumbnail": local_offering.thumbnail}
                )
        else:
            catalog_services.store_mirrored_thumbnail(
                offering=local_offering, file_name=file_name, content=content
            )
    else:
        catalog_services.clear_mirrored_file(offering=local_offering, field="thumbnail")


def push_resource_options(local_resource: resources_models.Resource):
    from waldur_api_client.api.marketplace_resources import (
        marketplace_resources_update_options,
    )
    from waldur_api_client.errors import UnexpectedStatus
    from waldur_api_client.models.resource_options_request import ResourceOptionsRequest

    offering = local_resource.offering
    client = get_client_for_offering(offering)
    try:
        logger.info(
            f"Pushing resource {local_resource} with backend ID {local_resource.backend_id} and"
            f" options {local_resource.options} to remote Waldur"
        )
        marketplace_resources_update_options.sync(
            client=client,
            # waldur_api_client types uuid as UUID, but accepts str at runtime.
            uuid=local_resource.backend_id,  # ty: ignore[invalid-argument-type]
            body=ResourceOptionsRequest(options=local_resource.options),
        )
    except (UnexpectedStatus, TransportError) as exc:
        logger.error("Unable to push resource options: %s", exc)


def push_resource_end_date(local_resource: resources_models.Resource):
    from waldur_api_client.api.marketplace_resources import (
        marketplace_resources_partial_update,
    )
    from waldur_api_client.errors import UnexpectedStatus
    from waldur_api_client.models.patched_resource_update_request import (
        PatchedResourceUpdateRequest,
    )

    offering = local_resource.offering
    if (
        local_resource.end_date
        and local_resource.end_date < datetime.datetime.today().date()
    ):
        logger.warning(
            "Skipping push of past end date %s for resource %s",
            local_resource.end_date,
            local_resource,
        )
        return
    client = get_client_for_offering(offering)
    try:
        logger.info(
            "Pushing resource %s with backend ID %s end_date %s to remote Waldur",
            local_resource,
            local_resource.backend_id,
            local_resource.end_date,
        )
        marketplace_resources_partial_update.sync(
            client=client,
            uuid=uuid.UUID(local_resource.backend_id),
            body=PatchedResourceUpdateRequest(end_date=local_resource.end_date),
        )
    except (UnexpectedStatus, TransportError) as exc:
        logger.error("Unable to push resource end date: %s", exc)


def reconcile_resource_end_date(local_resource: resources_models.Resource):
    """
    Compare local and remote resource end_date and reconcile.

    If the local end_date is in the past and the remote has a valid future date,
    pull the remote date instead of pushing the stale local one.
    Otherwise, push the local value to the remote if they differ.
    """
    from waldur_api_client.api.marketplace_resources import (
        marketplace_resources_partial_update,
        marketplace_resources_retrieve,
    )
    from waldur_api_client.errors import UnexpectedStatus
    from waldur_api_client.models.patched_resource_update_request import (
        PatchedResourceUpdateRequest,
    )
    from waldur_api_client.types import UNSET

    if (
        local_resource.offering.type != REMOTE_OFFERING
        or not local_resource.backend_id
        or local_resource.state
        in (
            ResourceStates.CREATING,
            ResourceStates.TERMINATING,
            ResourceStates.TERMINATED,
        )
    ):
        return
    client = get_client_for_offering(local_resource.offering)
    try:
        remote_resource = marketplace_resources_retrieve.sync(
            client=client, uuid=uuid.UUID(local_resource.backend_id)
        )
    except (UnexpectedStatus, TransportError) as exc:
        logger.error(
            "Unable to fetch remote resource end date reconciliation for resource %s: %s",
            local_resource,
            exc,
        )
        return

    remote_end_date = (
        None if remote_resource.end_date is UNSET else remote_resource.end_date
    )
    if remote_end_date == local_resource.end_date:
        logger.info(
            "Remote resource end date is in sync for resource %s", local_resource
        )
        return

    today = datetime.datetime.today().date()

    # If local end_date is in the past, do not push it to remote
    if local_resource.end_date and local_resource.end_date < today:
        if remote_end_date and remote_end_date >= today:
            # Pull the valid remote date instead
            old_end_date = local_resource.end_date
            resources_services.sync_resource_from_backend(
                resource=local_resource, end_date=remote_end_date
            )
            logger.info(
                "Pulled remote end date %s for resource %s (was %s)",
                remote_end_date,
                local_resource,
                old_end_date,
            )
            from waldur_mastermind.marketplace_remote import tasks as remote_tasks

            remote_events = fetch_resource_events_from_remote(local_resource)
            remote_tasks.notify_resource_end_date_pulled_from_remote.delay(
                local_resource.uuid.hex,
                str(old_end_date),
                str(remote_end_date),
                remote_events,
            )
        else:
            logger.warning(
                "Skipping push of past end date %s for resource %s "
                "(remote end_date: %s)",
                local_resource.end_date,
                local_resource,
                remote_end_date,
            )
        return

    try:
        logger.info(
            "Pushing local resource end date %s for resource %s to remote",
            local_resource.end_date,
            local_resource,
        )
        marketplace_resources_partial_update.sync(
            client=client,
            uuid=uuid.UUID(local_resource.backend_id),
            body=PatchedResourceUpdateRequest(end_date=local_resource.end_date),
        )
        return
    except (UnexpectedStatus, TransportError) as exc:
        logger.error(
            "Unable to push local resource end date %s for resource %s to remote: %s",
            local_resource.end_date,
            local_resource,
            exc,
        )
        return


def fetch_resource_events_from_remote(resource):
    """Fetch recent end_date-related events from remote Waldur for context."""
    try:
        client = get_client_for_offering(resource.offering)
        backend_uuid = str(uuid.UUID(resource.backend_id))
        scope_url = f"{client._base_url}/api/marketplace-resources/{backend_uuid}/"
        response = client.get_httpx_client().request(
            method="GET",
            url="/api/events/",
            params={
                "scope": scope_url,
                "event_type": "marketplace_resource_update_end_date_succeeded",
                "page_size": 10,
                "o": "-created",
            },
        )
        if response.status_code == 200:
            return response.json()
    except Exception as exc:
        logger.warning(
            "Unable to fetch remote events for resource %s: %s",
            resource,
            exc,
        )
    return []


def get_remote_offerings(
    client, remote_customer_uuid: uuid.UUID | str, category_uuid=None, fields=None
):
    from waldur_api_client.api.marketplace_public_offerings import (
        marketplace_public_offerings_list,
    )

    # Providers upgrade on their own schedule, and one on an earlier release
    # only matches the legacy name of a type.
    whitelist_types = expand_offering_types(
        offering_type
        for offering_type in plugins.manager.get_offering_types()
        if plugins.manager.enable_remote_support(offering_type)
    )

    params = {
        "shared": True,
        "allowed_customer_uuid": remote_customer_uuid,
        "type_": whitelist_types,
    }
    if category_uuid:
        params.update({"category_uuid": category_uuid})

    if fields:
        params.update({"field": fields})
    return sync_all_pages(marketplace_public_offerings_list, client=client, **params)


def upsert_offering(
    remote_offering: PublicOfferingDetails,
    local_category: catalog_models.Category,
    secret_options: dict | None = None,
    local_customer: structure_models.Customer | None = None,
    local_offering: catalog_models.Offering | None = None,
) -> catalog_models.Offering:
    # Map the state if it exists in remote_offering
    if hasattr(remote_offering, "state") and remote_offering.state:
        state = parse_offering_state(remote_offering.state.value)
    else:
        state = OfferingStates.DRAFT  # Default state if not provided
    if local_offering:
        catalog_services.update_mirrored_offering(
            offering=local_offering,
            values={
                "state": state,
                "category": local_category,
                **catalog_services.normalize_offering_options(
                    extract_fields(OFFERING_FIELDS, remote_offering.to_dict())
                ),
            },
        )
    else:
        local_offering, _ = catalog_services.upsert_mirrored_offering(
            type=REMOTE_OFFERING,
            backend_id=cast(uuid.UUID, remote_offering.uuid).hex,
            customer=local_customer,
            defaults={
                "state": state,
                # The remote may run an older Waldur that kept no option order.
                **catalog_services.normalize_offering_options(
                    extract_fields(OFFERING_FIELDS, remote_offering.to_dict())
                ),
                "category": local_category,
                "secret_options": secret_options,
                "billable": True,
            },
        )
    # Update related data
    update_offering_related_data(local_offering, remote_offering)
    return local_offering


def import_offering_image(
    local_offering: catalog_models.Offering, remote_offering: PublicOfferingDetails
):
    """Import offering image from remote offering"""
    image_url = remote_offering.image
    # If image URL is not provided, delete the local image
    if not image_url:
        logger.info("No image URL provided for offering %s", local_offering)
        if local_offering.image:
            catalog_services.clear_mirrored_file(offering=local_offering, field="image")
        return

    image_uuid = image_url.strip("/").split("/")[-1]

    try:
        validate_uuid(image_uuid)
    except ValidationError:
        logger.error(
            "Invalid image UUID for offering's image during sync: %s", image_uuid
        )
        return

    # Check if the image is already set by uuid
    if (
        local_offering.remote_image_uuid
        and local_offering.remote_image_uuid == uuid.UUID(image_uuid)
    ):
        return

    try:
        # Download the image from the remote offering
        image_resp = fetch_url(image_url)
        image_resp.raise_for_status()
    except httpx.HTTPError as e:
        logger.error(
            "Failed to download image for offering %s: %s",
            local_offering,
            e,
        )
        return

    # Create a BytesIO object from the image content
    content = io.BytesIO(image_resp.content)
    # Generate a unique file name for the image
    file_name = local_offering.uuid.hex

    try:
        catalog_services.store_mirrored_image(
            offering=local_offering,
            file_name=file_name,
            content=content,
            remote_image_uuid=image_uuid,
        )
    except ValueError as e:
        logger.error(
            "Failed to save image for offering %s: %s",
            local_offering,
            e,
        )


def import_offering_screenshots(local_offering: catalog_models.Offering):
    """Import offering screenshots from remote offering"""
    from waldur_api_client.api.marketplace_screenshots import (
        marketplace_screenshots_list,
    )
    from waldur_api_client.errors import UnexpectedStatus

    remote_offering_uuid = local_offering.backend_id
    if spent := spent_budget():
        # Resolving the remote's host could not be interrupted.
        logger.warning(
            "Not importing screenshots of offering %s: the budget of %s is spent.",
            local_offering,
            spent.limits,
        )
        return
    client = get_client_for_offering(local_offering)
    try:
        remote_screenshots = sync_all_pages(
            marketplace_screenshots_list,
            client=client,
            offering_uuid=[uuid.UUID(remote_offering_uuid)],
        )
    except (UnexpectedStatus, TransportError) as e:
        logger.error(
            "Error fetching screenshots for offering %s: %s",
            remote_offering_uuid,
            e,
        )
        return

    if not remote_screenshots:
        # If no remote screenshots, delete all local ones and return
        catalog_models.Screenshot.objects.filter(offering=local_offering).delete()
        return

    remote_screenshots_uuids = {
        remote_screenshot.uuid.hex for remote_screenshot in remote_screenshots
    }

    existing_screenshot_uuids = set(
        catalog_models.Screenshot.objects.filter(offering=local_offering).values_list(
            "backend_id", flat=True
        )
    )
    new_screenshot_uuids = remote_screenshots_uuids - existing_screenshot_uuids
    # Process each remote screenshot
    for remote_screenshot in remote_screenshots:
        remote_screenshot_uuid = remote_screenshot.uuid.hex
        if remote_screenshot_uuid not in new_screenshot_uuids:
            continue
        try:
            # Download remote image
            response = fetch_url(remote_screenshot.image)
            response.raise_for_status()
            remote_image_content = response.content
        except RemoteCallRefused as e:
            if spent_budget():
                # Every further fetch would be refused too.
                logger.warning(
                    "Stopped importing screenshots of offering %s: %s",
                    local_offering,
                    e,
                )
                break
            logger.warning(
                "Refused image for remote screenshot uuid %s: %s",
                remote_screenshot.uuid.hex,
                e,
            )
            continue
        except httpx.HTTPError as e:
            logger.warning(
                "Failed to download image for remote screenshot uuid %s, with image url %s, error: %s",
                remote_screenshot.uuid.hex,
                remote_screenshot.image,
                e,
            )
            continue
        try:
            # Create new screenshot
            content = io.BytesIO(remote_image_content)
            screenshot = catalog_models.Screenshot.objects.create(
                offering=local_offering,
                name=remote_screenshot.name,
                description=remote_screenshot.description,
                backend_id=remote_screenshot_uuid,
            )
            # Storage.save wraps a stream that is not a File itself.
            screenshot.image.save(f"{screenshot.uuid.hex}", cast(File, content))
        except ValueError as e:
            logger.error(
                "Failed to save image for remote screenshot uuid %s, with image url %s, error: %s",
                remote_screenshot.uuid.hex,
                remote_screenshot.image,
                e,
            )
            continue

        # Handle image thumbnail if present
        image_thumbnail_url = remote_screenshot.thumbnail
        budget_spent = False
        if image_thumbnail_url:
            try:
                response = fetch_url(image_thumbnail_url)
                response.raise_for_status()
                thumbnail_content = response.content
                screenshot.thumbnail.save(
                    screenshot.uuid.hex, cast(File, io.BytesIO(thumbnail_content))
                )
            except RemoteCallRefused as e:
                logger.warning(
                    "Refused thumbnail for remote screenshot uuid %s: %s",
                    remote_screenshot.uuid.hex,
                    e,
                )
                budget_spent = spent_budget() is not None
            except httpx.HTTPError as e:
                logger.warning(
                    "Failed to download thumbnail for remote screenshot uuid %s, with thumbnail url %s, error: %s",
                    remote_screenshot.uuid.hex,
                    image_thumbnail_url,
                    e,
                )

        screenshot.save()
        if budget_spent:
            break

    # Delete local screenshots that don't exist in remote offering
    catalog_models.Screenshot.objects.filter(offering=local_offering).exclude(
        backend_id__in=remote_screenshots_uuids
    ).delete()


def update_offering_related_data(
    local_offering: catalog_models.Offering,
    remote_offering: PublicOfferingDetails,
):
    with remote_call_limits(OFFERING_FILES_LIMITS):
        import_offering_image(local_offering, remote_offering)
        import_offering_screenshots(local_offering)
        import_offering_thumbnail(local_offering, remote_offering.thumbnail)

    local_components_map = import_offering_components(
        local_offering=local_offering,
        remote_components=cast("list[OfferingComponent]", remote_offering.components),
    )
    import_plans(
        local_offering=local_offering,
        remote_plans=cast("list[BasePublicPlan]", remote_offering.plans),
        local_components_map=local_components_map,
    )
    return local_offering


def get_resource_sync_status(resource):
    """
    Get resource sync status. To show the resource state in local and remote instances.
    """
    from waldur_api_client.api.marketplace_resources import (
        marketplace_resources_retrieve,
    )
    from waldur_api_client.errors import UnexpectedStatus

    try:
        client = get_client_for_offering(resource.offering)
        remote_resource = call_remote(
            marketplace_resources_retrieve.sync,
            client=client,
            uuid=resource.backend_id,
        )
        if not remote_resource.state:
            return {
                "local_state": resource.get_state_display(),
                "remote_state": None,
                "sync_status": RemoteResourceSyncStatus.SYNC_FAILED,
                "error": "Remote resource state is not available",
                "last_sync": None,
            }

        status_data = {
            "local_state": resource.get_state_display(),
            "remote_state": remote_resource.state.value,
            "sync_status": RemoteResourceSyncStatus.IN_SYNC
            if resource.state == parse_resource_state(remote_resource.state.value)
            else RemoteResourceSyncStatus.OUT_OF_SYNC,
            "last_sync": timezone.now(),
        }
        return status_data
    except (UnexpectedStatus, TransportError, ClientValidationError) as exc:
        message = f"Unable to fetch remote resource state for resource {resource.uuid}"
        # The remote's failure, not ours: no traceback, and not to Sentry.
        logger.warning("%s: %s", message, exc)
        raise RemoteStatusSyncFailed(
            error_message=message, error_description=describe_remote_error(exc)
        )


def get_resource_team(resource: resources_models.Resource):
    """
    Get remote resource team. To show the resource team in local and remote instances.
    """
    from waldur_api_client.api.marketplace_resources import (
        marketplace_resources_team_list,
    )
    from waldur_api_client.errors import UnexpectedStatus

    try:
        client = get_client_for_offering(resource.offering)
        remote_team = project_team_rows(
            sync_all_pages(
                marketplace_resources_team_list,
                client=client,
                uuid=resource.backend_id,
            )
        )

        local_roles = UserRole.objects.filter(scope=resource.project, is_active=True)

        team_data = []
        local_roles_lookup = {
            record.user.username: record.role.name for record in local_roles
        }
        # Extract all local usernames for efficient set operations
        local_usernames = set(local_roles_lookup.keys())
        processed_local_users = set()
        for remote_record in remote_team:
            full_name = remote_record.full_name
            remote_role = remote_record.role
            username = remote_record.username
            local_role = local_roles_lookup.get(username)

            if local_role:
                sync_status = (
                    RemoteResourceSyncStatus.IN_SYNC
                    if local_role == remote_role
                    else RemoteResourceSyncStatus.OUT_OF_SYNC
                )
                processed_local_users.add(username)
            else:
                local_role = "unknown"
                sync_status = RemoteResourceSyncStatus.SYNC_FAILED

            team_data.append(
                {
                    "full_name": full_name,
                    "local_role": local_role,
                    "remote_role": remote_role,
                    "sync_status": sync_status,
                }
            )

        # Find local users that weren't processed (don't exist in remote team)
        unprocessed_local_users = local_usernames - processed_local_users

        for username in unprocessed_local_users:
            local_role_record = next(
                record for record in local_roles if record.user.username == username
            )
            team_data.append(
                {
                    "full_name": local_role_record.user.full_name,
                    "local_role": local_role_record.role.name,
                    "remote_role": "Missing from remote",
                    "sync_status": RemoteResourceSyncStatus.SYNC_FAILED,
                }
            )
        return team_data
    except (UnexpectedStatus, TransportError, ClientValidationError) as exc:
        message = f"Unable to fetch remote team data for resource {resource.uuid}"
        # The remote's failure, not ours: no traceback, and not to Sentry.
        logger.warning("%s: %s", message, exc)
        raise RemoteStatusSyncFailed(
            error_message=message, error_description=describe_remote_error(exc)
        )


def get_resource_order_sync_status(resource: resources_models.Resource):
    """
    Get remote resource order sync status. To show the resource order state in local and remote instances.
    """
    from waldur_api_client.api.marketplace_orders import marketplace_orders_list
    from waldur_api_client.errors import UnexpectedStatus

    try:
        client = get_client_for_offering(resource.offering)
        remote_orders = sync_all_pages(
            marketplace_orders_list,
            client=client,
            resource_uuid=resource.backend_id,
        )
        local_orders = orders_models.Order.objects.filter(
            resource__backend_id=resource.backend_id
        )
        local_order_ids = {
            local_order.backend_id: local_order for local_order in local_orders
        }

        order_data = []
        for remote_order in remote_orders:
            local_order = local_order_ids.get(remote_order.uuid.hex)
            if not local_order:
                order_data.append(
                    {
                        "order_uuid": remote_order.uuid.hex,
                        "remote_state": remote_order.state.value,
                        "local_state": None,
                        "sync_status": RemoteResourceSyncStatus.SYNC_FAILED,
                    }
                )
            else:
                order_data.append(
                    {
                        "order_uuid": remote_order.uuid,
                        "remote_state": remote_order.state.value,
                        "local_state": local_order.get_state_display(),
                        "sync_status": RemoteResourceSyncStatus.IN_SYNC
                        if local_order.state == parse_order_state(remote_order.state)
                        else RemoteResourceSyncStatus.OUT_OF_SYNC,
                    }
                )
        return order_data

    except (UnexpectedStatus, TransportError, ClientValidationError) as exc:
        message = f"Unable to fetch remote order data for resource {resource.uuid}"
        # The remote's failure, not ours: no traceback, and not to Sentry.
        logger.warning("%s: %s", message, exc)
        raise RemoteStatusSyncFailed(
            error_message=message, error_description=describe_remote_error(exc)
        )


class GenericOrderAttribute:
    def __init__(self, attrs):
        self.attrs = attrs

    def to_dict(self):
        return self.attrs


def _check_object_status(serialized_instance, model_class, field, invert=False):
    """
    Check if a serialized object exists, this method is used to check if a project or user is soft-deleted or inactive.
    """
    try:
        _, pk = serialized_instance.split(":")
        obj = model_class.all_objects.get(pk=pk)
        value = getattr(obj, field)
        if invert:
            value = not value
        return {"found": True, "flagged": value, "pk": int(pk)}
    except (ValueError, model_class.DoesNotExist):
        return {"found": False, "flagged": False, "pk": None}


def log_permission_sync_skip_reason(serialized_project, serialized_user):
    """
    Log helper function why permission sync is being skipped due to object status.

    Checks if project/user objects exist but are soft-deleted/inactive and log the reason.
    """
    project_status = _check_object_status(
        serialized_project, structure_models.Project, "is_removed"
    )
    user_status = _check_object_status(
        serialized_user, structure_models.User, "is_active", invert=True
    )
    reasons = []

    if project_status["found"]:
        if project_status["flagged"]:
            reasons.append("soft-deleted project")
    else:
        reasons.append("project not found")

    if user_status["found"]:
        if user_status["flagged"]:
            reasons.append("inactive user")
    else:
        reasons.append("user not found")

    if reasons:
        message = "Skipping permission sync: %s" % ", ".join(reasons)
    else:
        message = "Skipping permission sync: project %s or user %s not found" % (
            serialized_project,
            serialized_user,
        )
    logger.warning(
        "%s (project_id=%s, user_id=%s, project=%s, user=%s)",
        message,
        project_status["pk"],
        user_status["pk"],
        serialized_project,
        serialized_user,
    )
