from __future__ import annotations

# SDK (waldur_api_client) imports are deferred to function-local scope (and a
# TYPE_CHECKING block for annotation-only symbols) to keep the heavy SDK out of
# process startup — see the "Lazy imports for heavy optional backends" section
# of CLAUDE.md.
import collections
import logging
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

import httpx
from celery.app import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.utils import dateparse, timezone
from httpx import TransportError
from rest_framework import exceptions as rf_exceptions
from rest_framework import status

from waldur_core.core.client import (
    ClientValidationError,
    get_waldur_client,
    remote_call_limits,
    sync_all_pages,
)
from waldur_core.core.enums import ReviewStates
from waldur_core.core.models import User
from waldur_core.core.utils import (
    broadcast_mail,
    deserialize_instance,
    format_homeport_link,
    get_system_robot,
    month_start,
    one_per_address,
    serialize_instance,
)
from waldur_core.logging.enums import EventType
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import get_users_with_permission
from waldur_core.structure import models as structure_models
from waldur_core.structure.exceptions import ServiceBackendError
from waldur_core.structure.tasks import BackgroundListPullTask, BackgroundPullTask
from waldur_mastermind.marketplace import order_callback
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.enums import (
    PENDING_ORDER_STATES,
    REMOTE_OFFERING,
    TERMINAL_ORDER_STATES,
    MaintenanceState,
    MissingUsagePolicies,
    OfferingStates,
    OfferingUserStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
    RobotAccountStates,
)
from waldur_mastermind.marketplace.maintenance import models as maintenance_models
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_checks
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.resources.utils import get_or_create_plan_period
from waldur_mastermind.marketplace.usage import models as usage_models
from waldur_mastermind.marketplace_remote import models as remote_models
from waldur_mastermind.marketplace_remote import (
    utils,
    utils_sync_remote_offerings,
)
from waldur_mastermind.marketplace_remote.constants import (
    OFFERING_COMPONENT_FIELDS,
    OFFERING_FIELDS,
    PLAN_FIELDS,
    REMOTE_PROJECTS_LIMITS,
    RESOURCE_FIELDS,
    TEAM_SYNC_LIMITS,
    USAGE_HISTORY_LIMITS,
)
from waldur_mastermind.marketplace_remote.options import RemoteServiceSecretOptions
from waldur_mastermind.marketplace_remote.utils import (
    get_client_for_offering,
    keep_local_plugin_options,
    pull_fields,
    pull_offering_user_runtime_state_fields,
    pull_values,
    sync_project_permission,
)

if TYPE_CHECKING:
    from waldur_api_client.client import AuthenticatedClient
    from waldur_api_client.models.base_public_plan import BasePublicPlan
    from waldur_api_client.models.base_public_plan_prices import BasePublicPlanPrices
    from waldur_api_client.models.base_public_plan_quotas import BasePublicPlanQuotas
    from waldur_api_client.models.maintenance_announcement import (
        MaintenanceAnnouncement as RemoteMaintenanceAnnouncement,
    )
    from waldur_api_client.models.offering_component import OfferingComponent
    from waldur_api_client.models.public_offering_details import PublicOfferingDetails
    from waldur_api_client.models.resource_state import ResourceState

logger = logging.getLogger(__name__)

# The SDK asks for UUID objects, but only writes them into the URL or the body, so
# the ids are passed as the strings they are stored as: hence the suppressions of
# invalid-argument-type on ``uuid`` and ``user`` below. It also types every field of
# a response as possibly unset, though a remote Waldur always returns the ones that
# are cast here.

# For logging purposes only
ORDER_STATES_MAP = {key: val for key, val in OrderStates.choices}
# The local order is already past its own reviews, so a remote order that still
# waits for approval, its project or its start date counts as executing here.
LOGICAL_LOCAL_ORDER_STATES_MAP = {
    "pending-consumer": OrderStates.EXECUTING,
    "pending-provider": OrderStates.EXECUTING,
    "pending-project": OrderStates.EXECUTING,
    "pending-start-date": OrderStates.EXECUTING,
    "executing": OrderStates.EXECUTING,
    "done": OrderStates.DONE,
    "erred": OrderStates.ERRED,
    "canceled": OrderStates.CANCELED,
    "rejected": OrderStates.CANCELED,  # If a remote order is rejected, the local one should switch from "executing" to "canceled"
}

DEFAULT_TOVERSION = "1.0"


class OfferingPullTask(BackgroundPullTask):
    def pull(self, local_offering: catalog_models.Offering):
        from waldur_api_client.api.marketplace_public_offerings import (
            marketplace_public_offerings_retrieve,
        )
        from waldur_api_client.errors import UnexpectedStatus

        if not local_offering.backend_id:
            logger.warning(
                "Skipping pull for offering %s because its backend_id is empty.",
                local_offering,
            )
            return
        try:
            client = get_client_for_offering(local_offering)
            remote_offering = marketplace_public_offerings_retrieve.sync(
                client=client,
                # waldur_api_client types uuid as UUID, but accepts str at runtime.
                uuid=local_offering.backend_id,  # ty: ignore[invalid-argument-type]
            )
            catalog_services.write_mirrored_fields(
                row=local_offering,
                values=pull_values(
                    OFFERING_FIELDS,
                    local_offering,
                    # The remote may run an older Waldur that kept no option order.
                    catalog_services.normalize_offering_options(
                        keep_local_plugin_options(
                            local_offering, remote_offering.to_dict()
                        )
                    ),
                ),
            )
            utils.import_offering_thumbnail(local_offering, remote_offering.thumbnail)
            self.sync_offering_components(
                local_offering,
                cast("list[OfferingComponent]", remote_offering.components),
            )
            self.sync_plans(
                local_offering, cast("list[BasePublicPlan]", remote_offering.plans)
            )
            self.sync_access_endpoints(local_offering, remote_offering)
            self.sync_terms_of_service(local_offering, remote_offering, client)
        except TransportError as exc:
            logger.warning(
                "Remote Waldur is unreachable while pulling offering %s (%s): %s",
                local_offering,
                RemoteServiceSecretOptions.of(local_offering).api_url or "",
                exc,
            )
        except UnexpectedStatus as exc:
            if exc.status_code == status.HTTP_404_NOT_FOUND:
                if local_offering.state == OfferingStates.ACTIVE:
                    local_offering = catalog_services.change_offering_state(
                        offering=local_offering,
                        action="archive",
                        actor=get_system_robot(),
                    )
                    logger.warning(exc)
                if local_offering.state == OfferingStates.ARCHIVED:
                    logger.debug("Offering %s is archived: ", local_offering)
            else:
                logger.exception(exc)

    def sync_terms_of_service(
        self,
        local_offering: catalog_models.Offering,
        remote_offering_data: PublicOfferingDetails,
        client: AuthenticatedClient,
    ):
        """Backwards compatibility for old-style ToS of remote offerings."""
        from waldur_api_client.api.marketplace_offering_terms_of_service import (
            marketplace_offering_terms_of_service_list,
        )
        from waldur_api_client.errors import UnexpectedStatus

        terms_of_service = getattr(remote_offering_data, "terms_of_service", "") or ""
        terms_of_service_link = (
            getattr(remote_offering_data, "terms_of_service_link", "") or ""
        )

        # New API client will automatically move terms of service to additional_properties since they are not in the expected schema
        if not terms_of_service and not terms_of_service_link:
            additional_props = getattr(
                remote_offering_data, "additional_properties", {}
            )
            terms_of_service = additional_props.get("terms_of_service", "") or ""
            terms_of_service_link = (
                additional_props.get("terms_of_service_link", "") or ""
            )

            # If still not found, check nested additional_properties
            if not terms_of_service and not terms_of_service_link:
                nested_props = additional_props.get("additional_properties", {})
                terms_of_service = nested_props.get("terms_of_service", "") or ""
                terms_of_service_link = (
                    nested_props.get("terms_of_service_link", "") or ""
                )

        if terms_of_service or terms_of_service_link:
            catalog_models.OfferingTermsOfService.objects.update_or_create(
                offering=local_offering,
                version=DEFAULT_TOVERSION,
                defaults={
                    "terms_of_service": terms_of_service,
                    "terms_of_service_link": terms_of_service_link,
                    "is_active": True,
                },
            )
        else:
            try:
                remote_terms_of_service_list = sync_all_pages(
                    marketplace_offering_terms_of_service_list,
                    client=client,
                    offering_uuid=remote_offering_data.uuid,
                )
                if not remote_terms_of_service_list:
                    logger.info(
                        "No terms of service found for offering %s", local_offering
                    )
                    catalog_models.OfferingTermsOfService.objects.filter(
                        offering=local_offering
                    ).delete()
                    return
                remote_terms_of_service = remote_terms_of_service_list[0]
                local_terms_of_service: catalog_models.OfferingTermsOfService | None = (
                    catalog_models.OfferingTermsOfService.objects.filter(
                        offering=local_offering,
                        version=remote_terms_of_service.version or DEFAULT_TOVERSION,
                    ).first()
                )
                fields = {
                    "terms_of_service": remote_terms_of_service.terms_of_service or "",
                    "terms_of_service_link": remote_terms_of_service.terms_of_service_link
                    or "",
                    "version": remote_terms_of_service.version or DEFAULT_TOVERSION,
                    "is_active": remote_terms_of_service.is_active,
                    "requires_reconsent": remote_terms_of_service.requires_reconsent,
                }
                if local_terms_of_service:
                    for field, value in fields.items():
                        setattr(local_terms_of_service, field, value)
                    local_terms_of_service.save()
                    logger.info(
                        "Updated existing ToS for offering %s (version %s)",
                        local_offering,
                        remote_terms_of_service.version or DEFAULT_TOVERSION,
                    )
                else:
                    catalog_models.OfferingTermsOfService.objects.create(
                        offering=local_offering, **fields
                    )
                    logger.info(
                        "Created new ToS for offering %s (version %s)",
                        local_offering,
                        remote_terms_of_service.version or DEFAULT_TOVERSION,
                    )
            except UnexpectedStatus as exc:
                logger.warning(
                    "Failed to sync terms of service for offering %s: %s",
                    local_offering,
                    exc,
                )

    def sync_access_endpoints(
        self,
        local_offering: catalog_models.Offering,
        remote_offering: PublicOfferingDetails,
    ):
        if not remote_offering.endpoints:
            return
        remote_endpoints = remote_offering.endpoints
        local_endpoints = local_offering.endpoints.all()
        remote_endpoints_map = {cast(str, item.url): item for item in remote_endpoints}
        local_endpoint_urls = {item.url for item in local_endpoints}

        new_urls = set(remote_endpoints_map.keys()) - local_endpoint_urls
        stale_urls = local_endpoint_urls - set(remote_endpoints_map.keys())
        existing_urls = local_endpoint_urls & set(remote_endpoints_map.keys())

        if stale_urls:
            local_offering.endpoints.filter(url__in=stale_urls).delete()
            logger.info(
                "Endpoints %s of offering %s have been deleted",
                stale_urls,
                local_offering,
            )

        for new_url in new_urls:
            # The remote Waldur is not trusted with what HomePort renders as
            # a link: its endpoints get the checks a local one gets.
            try:
                catalog_services.check_endpoint_url(local_offering, new_url)
            except rf_exceptions.ValidationError as error:
                logger.warning(
                    "Endpoint %s of offering %s is not stored: %s",
                    new_url,
                    local_offering,
                    error.detail,
                )
                continue
            catalog_models.OfferingAccessEndpoint.objects.create(
                url=new_url,
                name=remote_endpoints_map[new_url].name,
                offering=local_offering,
            )

        for existing_url in existing_urls:
            endpoint: catalog_models.OfferingAccessEndpoint = (
                local_offering.endpoints.get(url=existing_url)
            )
            if endpoint.name != remote_endpoints_map[existing_url].name:
                endpoint.name = cast(str, remote_endpoints_map[existing_url].name)
                endpoint.save(update_fields=["name"])

    def sync_offering_components(
        self,
        local_offering: catalog_models.Offering,
        remote_components: list[OfferingComponent],
    ):
        local_components = local_offering.components.all()
        remote_component_types_map = {item.type_: item for item in remote_components}
        local_component_types = [item.type for item in local_components]

        new_component_types = set(remote_component_types_map.keys()) - set(
            local_component_types
        )
        stale_component_types = set(local_component_types) - set(
            remote_component_types_map.keys()
        )
        existing_component_types = set(local_component_types) & set(
            remote_component_types_map.keys()
        )
        if stale_component_types:
            catalog_services.remove_mirrored_components(
                offering=local_offering, types=stale_component_types
            )
            logger.info(
                "Components %s of offering %s have been deleted",
                stale_component_types,
                local_offering,
            )

        utils.import_offering_components(
            local_offering,
            [
                comp
                for comp_type, comp in remote_component_types_map.items()
                if comp_type in new_component_types
            ],
        )

        for existing_component_type in existing_component_types:
            remote_component = remote_component_types_map[existing_component_type]
            local_component: catalog_models.OfferingComponent = (
                local_offering.components.get(type=existing_component_type)
            )
            catalog_services.write_mirrored_fields(
                row=local_component,
                values=pull_values(
                    OFFERING_COMPONENT_FIELDS,
                    local_component,
                    remote_component.to_dict(),
                ),
            )
            logger.info(
                "Component %s for offering %s has been updated",
                existing_component_type,
                local_offering,
            )

    def sync_plans(
        self,
        local_offering: catalog_models.Offering,
        remote_plans: list[BasePublicPlan],
    ):
        """
        Sync plans for an existing offering
        """
        local_plans = catalog_models.Plan.objects.filter(offering=local_offering)

        local_plan_uuids = [item.backend_id for item in local_plans]
        remote_plans_map = {cast(UUID, item.uuid).hex: item for item in remote_plans}

        new_plans = set(remote_plans_map.keys()) - set(local_plan_uuids)
        stale_plans = set(local_plan_uuids) - set(remote_plans_map.keys())
        existing_plans = set(local_plan_uuids) & set(remote_plans_map.keys())

        for stale_plan in catalog_services.archive_mirrored_plans(
            offering=local_offering, backend_ids=stale_plans
        ):
            logger.info(
                "Plan %s of offering %s has been archived",
                stale_plan,
                local_offering,
            )

        local_components_map = {
            item.type: item for item in local_offering.components.all()
        }
        new_remote_plans = [
            item for item in remote_plans if cast(UUID, item.uuid).hex in new_plans
        ]
        utils.import_plans(local_offering, new_remote_plans, local_components_map)

        for existing_plan_backend_id in existing_plans:
            remote_plan = remote_plans_map[existing_plan_backend_id]
            local_plan: catalog_models.Plan = local_offering.plans.get(
                backend_id=existing_plan_backend_id
            )
            updated_fields = catalog_services.write_mirrored_fields(
                row=local_plan,
                values=pull_values(PLAN_FIELDS, local_plan, remote_plan.to_dict()),
            )

            self.sync_plan_components(local_plan, remote_plan)

            if updated_fields:
                logger.info(
                    "Plan %s for offering %s has been updated",
                    local_plan.name,
                    local_offering,
                )

    def sync_plan_components(
        self, local_plan: catalog_models.Plan, remote_plan: BasePublicPlan
    ):
        """
        Sync plan componets for an existing plan
        This method skips check of stale plan components, because it assumes they have been already removed in `sync_components` method
        """
        local_offering = local_plan.offering
        local_offering_components = local_offering.components
        local_plan_components = set(
            local_plan.components.all().values_list("component__type", flat=True)
        )
        remote_prices = cast("BasePublicPlanPrices", remote_plan.prices).to_dict()
        remote_quotas = cast("BasePublicPlanQuotas", remote_plan.quotas).to_dict()
        remote_plan_components = set(remote_prices.keys()) | set(remote_quotas.keys())

        new_plan_components = remote_plan_components - local_plan_components

        existing_plan_components = local_plan_components & remote_plan_components

        for component_type in new_plan_components:
            plan_component = catalog_services.create_mirrored_plan_component(
                plan=local_plan,
                component=local_offering_components.get(type=component_type),
                price=remote_prices[component_type],
                amount=remote_quotas[component_type],
            )
            logger.info(
                "Plan component %s of offering %s has been created",
                plan_component,
                local_plan.offering,
            )

        for existing_plan_component in existing_plan_components:
            local_component: catalog_models.OfferingComponent = (
                local_offering_components.get(type=existing_plan_component)
            )
            local_plan_component: catalog_models.PlanComponent = (
                local_plan.components.get(component=local_component)
            )
            changed_fields = catalog_services.write_mirrored_fields(
                row=local_plan_component,
                values=pull_values(
                    ["price", "amount"],
                    local_plan_component,
                    {
                        "price": remote_prices[existing_plan_component],
                        "amount": remote_quotas[existing_plan_component],
                    },
                ),
            )

            if changed_fields:
                logger.info(
                    "Plan component %s of offering %s has been updated",
                    existing_plan_component,
                    local_offering,
                )


class OfferingListPullTask(BackgroundListPullTask):
    """Pull and synchronize remote marketplace offerings.

    This task synchronizes offerings from remote Waldur instances, updating
    local offering data including components, plans, and access endpoints.
    Runs every 60 minutes via celery beat.
    """

    name = "waldur_mastermind.marketplace_remote.pull_offerings"
    pull_task = OfferingPullTask

    def get_pulled_objects(self):
        return catalog_models.Offering.objects.filter(
            type=REMOTE_OFFERING, secret_options__has_keys=["api_url", "token"]
        ).exclude(backend_id="")


class OfferingUserPullTask(BackgroundPullTask):
    def pull(self, local_offering: catalog_models.Offering):
        from waldur_api_client.api.marketplace_offering_users import (
            marketplace_offering_users_list,
        )
        from waldur_api_client.models.offering_user_field_enum import (
            OfferingUserFieldEnum,
        )

        client = get_client_for_offering(local_offering)
        remote_offering_users = {
            remote_offering_user.user_username: remote_offering_user
            for remote_offering_user in sync_all_pages(
                marketplace_offering_users_list,
                client=client,
                offering_uuid=[UUID(local_offering.backend_id)],
                field=[
                    OfferingUserFieldEnum.USER_USERNAME,
                    OfferingUserFieldEnum.USERNAME,
                    OfferingUserFieldEnum.RUNTIME_STATE,
                    OfferingUserFieldEnum.SERVICE_PROVIDER_COMMENT,
                    OfferingUserFieldEnum.SERVICE_PROVIDER_COMMENT_URL,
                ],
            )
        }
        # Build lookup dicts upfront to avoid N+1 queries
        local_offering_user_objects = {
            offering_user.user.username: offering_user
            for offering_user in accounts_models.OfferingUser.objects.filter(
                offering=local_offering
            ).select_related("user", "offering__customer")
        }
        local_offering_users = {
            username: offering_user.username
            for username, offering_user in local_offering_user_objects.items()
        }
        usernames = set(remote_offering_users.keys()) | set(local_offering_users.keys())
        user_map = {
            user.username: user for user in User.objects.filter(username__in=usernames)
        }

        missing = set(remote_offering_users.keys()) - set(local_offering_users.keys())
        for local_username in missing:
            if local_username not in user_map:
                logger.debug(
                    "Skipping missing offering user synchronization because user "
                    "with username %s is not available in the local database.",
                    local_username,
                )
                continue
            user = user_map[local_username]
            remote_offering_user = remote_offering_users[local_username]
            remote_username = remote_offering_user.username
            # Through the shared creator so a provider-scoped offering gets a
            # backed account; the remote's username only applies outside it.
            # state is passed rather than left to the creator's own rule, which
            # would open an account with a username as OK -- that is a change to
            # what this sync means and does not belong in this branch.
            offering_user, _ = accounts_utils.create_offering_user(
                user,
                local_offering,
                username=remote_username if isinstance(remote_username, str) else "",
                state=OfferingUserStates.CREATION_REQUESTED,
            )
            if offering_user.state != OfferingUserStates.DELETED:
                pull_offering_user_runtime_state_fields(
                    offering_user, remote_offering_user
                )

        stale = set(local_offering_users.keys()) - set(remote_offering_users.keys())
        for local_username in stale:
            if local_username not in user_map:
                try:
                    user = User.all_objects.get(username=local_username)
                    if not user.is_active:
                        logger.info(
                            "Skipping offering user synchronization for deactivated user %s",
                            local_username,
                        )
                        continue
                except User.DoesNotExist:
                    logger.debug(
                        "Skipping missing offering user synchronization because user "
                        "with username %s does not exist.",
                        local_username,
                    )
                    continue
            # O(1) lookup instead of database query
            offering_user = local_offering_user_objects[local_username]
            offering_user.delete()

        common = set(local_offering_users.keys()) & set(remote_offering_users.keys())
        for local_username in common:
            remote_offering_user = remote_offering_users[local_username]
            remote_username = remote_offering_user.username
            offering_user = local_offering_user_objects[local_username]
            # A backed account's username is owned by its provider account, so
            # the remote's name does not apply: under provider scope the two
            # routinely differ, and writing here would raise every hour.
            if (
                isinstance(remote_username, str)
                and not offering_user.is_provider_backed
                and offering_user.username != remote_username
            ):
                offering_user.username = remote_username
                offering_user.save(update_fields=["username"])
            if offering_user.state != OfferingUserStates.DELETED:
                pull_offering_user_runtime_state_fields(
                    offering_user, remote_offering_user
                )


class OfferingUserListPullTask(BackgroundListPullTask):
    """Pull and synchronize remote marketplace offering users.

    This task synchronizes user associations with marketplace offerings from
    remote Waldur instances, including usernames and runtime metadata
    (runtime_state, service provider comments).
    Runs every 60 minutes via celery beat.
    """

    name = "waldur_mastermind.marketplace_remote.pull_offering_users"
    pull_task = OfferingUserPullTask

    def get_pulled_objects(self):
        # Accounts of a remote offering are managed by the remote Waldur, so
        # they are pulled independently of plugin options, which are synced
        # from the remote offering.
        return catalog_models.Offering.objects.filter(
            type=REMOTE_OFFERING, secret_options__has_keys=["api_url", "token"]
        )


class ResourcePullTask(BackgroundPullTask):
    def pull(self, local_resource: resources_models.Resource):
        from waldur_api_client.api.marketplace_resources import (
            marketplace_resources_retrieve,
        )

        client = get_client_for_offering(local_resource.offering)
        remote_resource = marketplace_resources_retrieve.sync(
            client=client,
            # waldur_api_client types uuid as UUID, but accepts str at runtime.
            uuid=local_resource.backend_id,  # ty: ignore[invalid-argument-type]
        )
        values = utils.pull_values(
            RESOURCE_FIELDS, local_resource, remote_resource.to_dict()
        )
        if local_resource.effective_id != remote_resource.backend_id:
            values["effective_id"] = remote_resource.backend_id
        resources_services.sync_resource_from_backend(resource=local_resource, **values)
        utils.import_resource_orders(local_resource)
        # Compared with the state read before the orders were imported, as
        # always: an imported order may move the stored one meanwhile.
        remote_state = utils.parse_resource_state(
            cast("ResourceState", remote_resource.state).value
        )
        if remote_state != local_resource.state:
            resources_services.sync_resource_from_backend(
                resource=local_resource, state=remote_state
            )


class ResourceListPullTask(BackgroundListPullTask):
    """Pull and synchronize remote marketplace resources.

    This task synchronizes resource data from remote Waldur instances,
    updating local resource states and importing remote orders when needed.
    Runs every 60 minutes via celery beat.
    """

    name = "waldur_mastermind.marketplace_remote.pull_resources"
    pull_task = ResourcePullTask

    def get_pulled_objects(self):
        return resources_models.Resource.objects.filter(
            offering__type=REMOTE_OFFERING
        ).exclude(backend_id="")


@shared_task(
    name="waldur_mastermind.marketplace_remote.reconcile_resource_end_dates",
)
def reconcile_resource_end_dates():
    resources = (
        resources_models.Resource.objects.filter(offering__type=REMOTE_OFFERING)
        .exclude(backend_id="")
        .exclude(
            state__in=[
                ResourceStates.CREATING,
                ResourceStates.TERMINATING,
                ResourceStates.TERMINATED,
            ]
        )
    )
    for resource in resources:
        utils.reconcile_resource_end_date(resource)


def remote_create_is_past_push(resource, today) -> bool:
    """Whether a never-pushed remote creation can no longer be submitted.

    The effective end date has to have been reached, the same day the end-date
    sweep would act. The project end date copied into the remote create also
    has to be before yesterday. Core refuses an end date before its own today,
    and the two sides can disagree about today by a day, so cancelling on the
    end date itself would still race a push that core accepts. A project that
    can still be created is left alone: this check runs once, and a push that
    starts afterwards would still succeed. The resource's own end date does
    not change that, because the remote call copies the project end date.
    """
    effective = resource.effective_end_date
    if effective is None or effective > today:
        return False
    project_end = resource.project.end_date if resource.project_id else None
    cutoff = today - timedelta(days=1)
    return project_end is not None and project_end < cutoff


@shared_task(
    name="waldur_mastermind.marketplace_remote.cancel_unpushed_orders_past_end_date"
)
def cancel_unpushed_orders_past_end_date():
    """Cancel a remote creation that never reached the remote Waldur.

    An EXECUTING create with no backend id has not been submitted. The order
    pull cannot finish it, and once the project end date is past the remote
    Waldur will not create the project either. Cancelling terminates the
    resource, which lets the expired project close. A remote project that
    already exists is left for later (#1614). A remote that cannot be reached
    is left for the next run.
    """
    today = timezone.localdate()
    orders = orders_models.Order.objects.filter(
        offering__type=REMOTE_OFFERING,
        type=OrderTypes.CREATE,
        state=OrderStates.EXECUTING,
        backend_id="",
        resource__state=ResourceStates.CREATING,
        resource__backend_id="",
    ).select_related("resource", "resource__project", "resource__offering", "offering")
    for order in orders:
        resource = order.resource
        if not remote_create_is_past_push(resource, today):
            continue
        try:
            remote_project = utils.get_remote_project(order.offering, resource.project)
        except Exception:
            logger.warning(
                "Leaving unpushed order %s: its remote project could not be checked.",
                order.uuid.hex,
                exc_info=True,
            )
            continue
        if remote_project is not None:
            continue
        try:
            _cancel_unpushed_order(order)
        except Exception:
            logger.exception(
                "Unable to cancel unpushed order %s past its end date.",
                order.uuid.hex,
            )


def _cancel_unpushed_order(order: orders_models.Order) -> None:
    comment = "The remote order was never submitted, and the end date has passed."
    with transaction.atomic():
        locked, resource = order_checks.lock_resource_then_order(order)
        if (
            locked.state != OrderStates.EXECUTING
            or locked.type != OrderTypes.CREATE
            or locked.backend_id
            or resource is None
            or resource.state != ResourceStates.CREATING
            or resource.backend_id
            or not remote_create_is_past_push(resource, timezone.localdate())
        ):
            return
        orders_services.cancel_order(order=locked, termination_comment=comment)


@shared_task(
    name="waldur_mastermind.marketplace_remote.notify_resource_end_date_pulled_from_remote"
)
def notify_resource_end_date_pulled_from_remote(
    resource_uuid, old_end_date, new_end_date, remote_events=None
):
    """Send notification when a resource's end date is pulled from remote.

    This happens when the local end_date was in the past and the remote
    has a valid future date, so we sync from remote instead of pushing.
    """
    from waldur_core.logging import event_logger

    try:
        resource = resources_models.Resource.objects.get(uuid=resource_uuid)
    except resources_models.Resource.DoesNotExist:
        logger.warning("Resource %s not found for end date notification", resource_uuid)
        return

    # Emit audit log event
    event_logger.emit(
        "End date of marketplace resource %(resource_name)s has been automatically "
        "updated from %(old_end_date)s to %(new_end_date)s "
        "(synced from remote allocation)."
        % {
            "resource_name": event_logger.literal(resource.name),
            "old_end_date": event_logger.literal(old_end_date),
            "new_end_date": event_logger.literal(new_end_date),
        },
        event_type=EventType.MARKETPLACE_RESOURCE_UPDATE_END_DATE_SUCCEEDED,
        event_context={"resource": resource},
        scopes=[resource, resource.project, resource.project.customer],
    )

    # Determine recipients: users with APPROVE_ORDER permission on the project/customer
    # One account per address, as when this collected a set of addresses.
    recipients = one_per_address(
        user
        for scope in [resource.project, resource.project.customer]
        for user in get_users_with_permission(scope, PermissionEnum.APPROVE_ORDER)
        .exclude(email="")
        .exclude(notifications_enabled=False)
        .order_by("id")
    )

    if not recipients:
        logger.info(
            "No recipients found for end date sync notification for resource %s",
            resource,
        )
        return

    resource_url = format_homeport_link(
        "project-resource-details/{resource_uuid}/",
        project_uuid=resource.project.uuid.hex,
        resource_uuid=resource.uuid.hex,
    )

    context = {
        "resource": resource,
        "old_end_date": old_end_date,
        "new_end_date": new_end_date,
        "resource_url": resource_url,
        "remote_events": remote_events or [],
    }

    broadcast_mail(
        "marketplace_remote",
        "resource_end_date_pulled_from_remote",
        context,
        recipients,
        scope=resource,
    )


@shared_task
def pull_offering_resources(serialized_offering):
    """Pull resources for a specific offering.

    This task pulls all resources associated with a specific offering,
    triggering individual resource pull tasks for each resource.
    Used for targeted synchronization of a single offering's resources.
    """
    offering = deserialize_instance(serialized_offering)
    resources = resources_models.Resource.objects.filter(offering=offering).exclude(
        backend_id=""
    )
    for resource in resources:
        ResourcePullTask().delay(serialize_instance(resource))


def pull_remote_order_state(local_order: orders_models.Order):
    """Fetch the remote order and the local state it maps to.

    Returns ``(None, None)`` when the remote state is unknown: the local order
    is then left as is, so a newer remote Waldur does not break the pull.
    """
    from waldur_api_client.api.marketplace_orders import (
        marketplace_orders_retrieve,
    )

    client = get_client_for_offering(local_order.offering)
    try:
        remote_order = marketplace_orders_retrieve.sync(
            client=client,
            # waldur_api_client types uuid as UUID, but accepts str at runtime.
            uuid=local_order.backend_id,  # ty: ignore[invalid-argument-type]
        )
    except ValueError as e:
        # The SDK rejects an order state it does not know.
        logger.warning(
            "Unable to parse the remote order of local order %s, leaving it as is: %s",
            local_order,
            e,
        )
        return None, None

    remote_state = getattr(remote_order.state, "value", None)
    correct_local_order_state = LOGICAL_LOCAL_ORDER_STATES_MAP.get(remote_state)
    if correct_local_order_state is None:
        logger.warning(
            "The order in remote Waldur has unexpected state %s, leaving local order %s as is.",
            remote_state,
            local_order,
        )
        return None, None
    return remote_order, correct_local_order_state


class OrderPullTask(BackgroundPullTask):
    def pull(self, local_order: orders_models.Order):
        if not local_order.backend_id:
            return
        remote_order, correct_local_order_state = pull_remote_order_state(local_order)
        if remote_order is None:
            return

        if local_order.state != correct_local_order_state:
            logger.info(
                "Local order state %s is different from remote order state %s. Setting local order state to %s.",
                local_order.get_state_display(),
                remote_order.state.value,
                ORDER_STATES_MAP[correct_local_order_state],
            )
            orders_services.sync_order_state(local_order, correct_local_order_state)

        local_resource = local_order.resource

        backend_id = remote_order.marketplace_resource_uuid
        if backend_id and local_resource.backend_id != backend_id:
            resources_services.sync_resource_from_backend(
                resource=local_resource, backend_id=backend_id
            )

        pull_fields(("error_message",), local_order, remote_order.to_dict())

    def set_instance_erred(self, instance: orders_models.Order, error_message):
        """Mark order as erred and save error message."""
        if instance.state in PENDING_ORDER_STATES:
            orders_services.fail_order(
                order_or_resource=instance,
                error_message=error_message,
                skip_if_finished=True,
            )
        elif instance.error_message != error_message:
            instance.error_message = error_message
            instance.save(update_fields=["error_message"])


class OrderStatePullTask(OrderPullTask):
    def pull(self, local_order: orders_models.Order):
        super().pull(local_order)
        local_order.refresh_from_db()
        if local_order.state not in TERMINAL_ORDER_STATES:
            self.retry()


class OrderListPullTask(BackgroundListPullTask):
    """Pull and synchronize remote marketplace orders.

    This task synchronizes order states from remote Waldur instances,
    updating local order states and associated resource backend IDs.
    Only processes non-terminal orders. Runs every 60 minutes via celery beat.
    """

    name = "waldur_mastermind.marketplace_remote.pull_orders"
    pull_task = OrderPullTask

    def get_pulled_objects(self):
        return (
            orders_models.Order.objects.filter(offering__type=REMOTE_OFFERING)
            .exclude(state__in=TERMINAL_ORDER_STATES)
            .exclude(backend_id="")
        )


class ErredOrderPullTask(OrderPullTask):
    """Synchronises state for an erred local order and a linked resource.

    If a local order with UPDATE or TERMINATE type has a link to a remote order with a valid state,
    the state of local objects are adjusted accordingly.
    Valid states for a remote order: PENDING_CONSUMER, PENDING_PROVIDER, PENDING_PROJECT,
    PENDING_START_DATE and EXECUTING.
    """

    def pull(self, local_order: orders_models.Order):
        if not local_order.backend_id:
            return
        remote_order, correct_local_order_state = pull_remote_order_state(local_order)
        if remote_order is None:
            return
        local_resource: resources_models.Resource = local_order.resource

        if (
            local_order.state != correct_local_order_state
            and correct_local_order_state == OrderStates.EXECUTING
        ):
            logger.info(
                "Erred order %s: remote state is %s, updating local one.",
                local_order,
                remote_order.state.value,
            )
            orders_services.start_order_execution(
                order=local_order, update_resource_state=True
            )

        backend_id = remote_order.marketplace_resource_uuid
        if backend_id and local_resource.backend_id != backend_id:
            resources_services.sync_resource_from_backend(
                resource=local_resource, backend_id=backend_id
            )

        pull_fields(["error_message"], local_order, remote_order.to_dict())


class ErredOrderListPullTask(BackgroundListPullTask):
    """Pull and synchronize erred remote marketplace orders.

    This task specifically handles erred local orders that may have been
    resolved in remote Waldur instances. It synchronizes UPDATE and TERMINATE
    order states and adjusts local resource states accordingly.
    Runs daily via celery beat.
    """

    name = "waldur_mastermind.marketplace_remote.pull_erred_orders"
    pull_task = ErredOrderPullTask

    def get_pulled_objects(self):
        return (
            orders_models.Order.objects.filter(offering__type=REMOTE_OFFERING)
            .exclude(backend_id="")
            .filter(
                state=OrderStates.ERRED,
                type__in=[OrderTypes.UPDATE, OrderTypes.TERMINATE],
                created__month=timezone.now().month,
            )
        )


@shared_task
def pull_offering_orders(serialized_offering):
    """Pull orders for a specific offering.

    This task pulls all non-terminal orders associated with a specific offering,
    triggering individual order pull tasks for each order.
    Used for targeted synchronization of a single offering's orders.
    """
    offering = deserialize_instance(serialized_offering)
    orders = (
        orders_models.Order.objects.filter(offering=offering)
        .exclude(state__in=TERMINAL_ORDER_STATES)
        .exclude(backend_id="")
    )
    for order in orders:
        OrderPullTask().delay(serialize_instance(order))


def _resolve_missing_usage_policy(remote_usage) -> str:
    """Read the missing-usage policy off a remote usage record.

    A remote Waldur older than the one that introduced ``missing_usage_policy``
    only returns the deprecated ``recurring`` boolean.

    The generated client model is attrs-slotted with no ``__getattr__``, so
    until the pinned SDK is regenerated the field never becomes an attribute —
    it arrives in ``additional_properties``. Read both, so an upgraded remote
    is honoured without waiting for the SDK bump.
    """
    policy = getattr(remote_usage, "missing_usage_policy", None)
    if policy is None:
        extra = getattr(remote_usage, "additional_properties", None) or {}
        policy = extra.get("missing_usage_policy")
    if isinstance(policy, str) and policy in MissingUsagePolicies.values:
        return policy
    if getattr(remote_usage, "recurring", False) is True:
        return MissingUsagePolicies.REUSE
    return MissingUsagePolicies.NONE


class UsagePullTask(BackgroundPullTask):
    def run(self, serialized_instance, **kwargs):
        instance = deserialize_instance(serialized_instance)
        try:
            self.pull(instance, **kwargs)
        except ServiceBackendError as e:
            self.on_pull_fail(instance, e)
        else:
            self.on_pull_success(instance)

    def pull(self, local_resource: resources_models.Resource, from_creation_date=False):
        """Pull resource usage either from 4 month ago or since resource creation date.

        Optimized to fetch all user usages upfront to avoid N+1 API calls.
        Previously, this method made N+1 API calls per resource (1 for component usages,
        N for user usages per component). Now it makes only 2 API calls total.
        """
        from waldur_api_client.api.marketplace_component_usages import (
            marketplace_component_usages_list,
        )
        from waldur_api_client.api.marketplace_component_user_usages import (
            marketplace_component_user_usages_list,
        )

        client = get_client_for_offering(local_resource.offering)
        today = datetime.today()
        limits = None
        if from_creation_date:
            start_date = month_start(local_resource.created)
            limits = USAGE_HISTORY_LIMITS
        else:
            start_date = month_start(today - relativedelta(months=4))

        logger.info("Pulling resource %s usages from %s", local_resource, start_date)

        # Fetch remote component usages (1 API call)
        remote_usages = sync_all_pages(
            marketplace_component_usages_list,
            client=client,
            limits=limits,
            resource_uuid=local_resource.backend_id,
            date_after=start_date.date(),
        )

        usage_count = len(remote_usages) if remote_usages else 0
        logger.info("Processing %d usages for resource %s", usage_count, local_resource)

        # Fetch ALL user usages for this resource upfront (1 API call)
        # This replaces N API calls with 1, significantly reducing remote API load
        all_user_usages = sync_all_pages(
            marketplace_component_user_usages_list,
            client=client,
            limits=limits,
            resource_uuid=local_resource.backend_id,
            date_after=start_date.date(),
        )

        # Group user usages by (billing_period, component_type) for O(1) lookup
        user_usages_by_key = collections.defaultdict(list)
        for user_usage in all_user_usages or []:
            key = (user_usage.billing_period, user_usage.component_type)
            user_usages_by_key[key].append(user_usage)

        logger.info(
            "Fetched %d user usages for resource %s",
            len(all_user_usages) if all_user_usages else 0,
            local_resource,
        )

        # Pre-fetch offering components to avoid repeated DB queries
        offering_components = {
            oc.type: oc
            for oc in catalog_models.OfferingComponent.objects.filter(
                offering=local_resource.offering
            )
        }

        # Same for offering users, which _process_user_usages would otherwise
        # look up once per user usage - that is once per usage per user.
        # (offering, username) is not unique, only (offering, user) is, so
        # order explicitly and keep the first match: the unordered .first()
        # this replaces picked an arbitrary row among duplicates.
        offering_users_by_username = {}
        for offering_user in (
            accounts_models.OfferingUser.objects.filter(
                offering=local_resource.offering
            )
            .exclude(username="")
            .exclude(username=None)
            .order_by("id")
        ):
            offering_users_by_username.setdefault(offering_user.username, offering_user)

        processed_count = 0
        for remote_usage in remote_usages:
            offering_component = offering_components.get(remote_usage.type_)
            if not offering_component:
                continue

            usage_date = remote_usage.date
            if usage_date < local_resource.created:
                logger.info(
                    f"Invalid component usage date detected for resource {local_resource.id}"
                )
                continue

            defaults = {
                "usage": remote_usage.usage,
                "description": remote_usage.description,
                "created": remote_usage.created,
                "date": usage_date,
                # Older remote Waldur deployments only expose the deprecated
                # `recurring` boolean; map it onto the policy in that case.
                "missing_usage_policy": _resolve_missing_usage_policy(remote_usage),
                "backend_id": remote_usage.uuid.hex,
            }
            plan_period = get_or_create_plan_period(local_resource, usage_date)
            component_usage, _ = usage_models.ComponentUsage.objects.update_or_create(
                resource=local_resource,
                component=offering_component,
                plan_period=plan_period,
                billing_period=remote_usage.billing_period,
                defaults=defaults,
            )

            # Look up user usages from pre-fetched dict (O(1) instead of API call)
            key = (remote_usage.billing_period, remote_usage.type_)
            remote_user_usages = user_usages_by_key.get(key, [])
            if remote_user_usages:
                self._process_user_usages(
                    component_usage, remote_user_usages, offering_users_by_username
                )

            processed_count += 1
            if processed_count % 50 == 0:
                logger.info(
                    "Processed %d/%d usages for resource %s",
                    processed_count,
                    usage_count,
                    local_resource,
                )

        logger.info(
            "Completed pulling %d usages for resource %s",
            processed_count,
            local_resource,
        )

    def _process_user_usages(
        self, component_usage, remote_user_usages, offering_users_by_username
    ):
        """Process user usages for a component usage."""
        for remote_user_usage in remote_user_usages:
            if not remote_user_usage.username:
                continue
            if not remote_user_usage.usage:
                usage = Decimal(0)
            else:
                usage = Decimal(remote_user_usage.usage)
            offering_user = offering_users_by_username.get(remote_user_usage.username)
            usage_models.ComponentUserUsage.objects.update_or_create(
                component_usage=component_usage,
                username=remote_user_usage.username,
                defaults={
                    "usage": usage,
                    "user": offering_user,
                },
            )


class UsageListPullTask(BackgroundListPullTask):
    """Pull and synchronize remote marketplace resource usage data.

    This task synchronizes component usage data from remote Waldur instances,
    including both regular usage and user-specific usage metrics.
    Pulls usage data from the last 4 months. Runs every 60 minutes via celery beat.
    """

    name = "waldur_mastermind.marketplace_remote.pull_usage"
    pull_task = UsagePullTask

    def get_pulled_objects(self):
        return resources_models.Resource.objects.exclude(backend_id="").filter(
            offering__type=REMOTE_OFFERING
        )


@shared_task
def pull_offering_usage(serialized_offering):
    """Pull usage data for a specific offering.

    This task pulls usage data for all resources associated with a specific
    offering, starting from each resource's creation date.
    Used for targeted synchronization of a single offering's usage data.
    """
    offering = deserialize_instance(serialized_offering)
    resources = resources_models.Resource.objects.exclude(backend_id="").filter(
        offering=offering
    )
    for resource in resources:
        UsagePullTask().delay(serialize_instance(resource), from_creation_date=True)


# Monkey-patch the API client's RobotAccountStates to handle different enum versions
# Some versions use IntEnum with integer values (VALUE_1=1, VALUE_2=2, etc.)
# Other versions use StrEnum with string values (OK="OK", CREATING="Creating", etc.)
# The SDK enum is imported and patched lazily (see "Lazy imports for heavy optional
# backends" in CLAUDE.md) rather than at module import time.
_original_new = None
_is_int_enum = False
_robot_account_states_patched = False
# Serialise the lazy patch: unlike the previous import-time patch (which ran under
# the import lock), first-use installation can be reached by two threads at once
# under a threaded/gevent Celery pool. Without this, the second thread could
# capture the already-patched __new__ as _original_new and recurse infinitely.
_patch_lock = threading.Lock()

# Mapping from display strings to both integer and string enum values
_STATE_DISPLAY_TO_INT = {
    "Requested": 1,
    "Creating": 2,
    "OK": 3,
    "Requested deletion": 4,
    "Deleted": 5,
    "Error": 6,
}
_STATE_INT_TO_DISPLAY = {v: k for k, v in _STATE_DISPLAY_TO_INT.items()}


def _patched_new(cls, value):
    """Handle both IntEnum and StrEnum versions of RobotAccountStates.

    Fixes PUHURI-PORTALS-DC4: ValueError: 3 is not a valid RobotAccountStates
    """
    if _is_int_enum:
        # IntEnum version expects integer values
        if isinstance(value, str):
            if value in _STATE_DISPLAY_TO_INT:
                # Convert display string to integer
                value = _STATE_DISPLAY_TO_INT[value]
            elif value.isdigit():
                # Handle numeric strings like "3"
                value = int(value)
    else:
        # StrEnum version expects string values
        if isinstance(value, int):
            # Convert integer to display string
            if value in _STATE_INT_TO_DISPLAY:
                value = _STATE_INT_TO_DISPLAY[value]
        elif isinstance(value, str) and value.isdigit():
            # Handle numeric strings like "3" - convert to display string
            int_value = int(value)
            if int_value in _STATE_INT_TO_DISPLAY:
                value = _STATE_INT_TO_DISPLAY[int_value]
    # Set before this function is installed as __new__.
    return cast("Callable[..., Any]", _original_new)(cls, value)


def _patch_robot_account_states():
    """Lazily install the RobotAccountStates ``__new__`` patch on first use.

    Deferred so importing this module does not pull the SDK enum in at process
    startup — see "Lazy imports for heavy optional backends" in CLAUDE.md.
    """
    global _original_new, _is_int_enum, _robot_account_states_patched
    if _robot_account_states_patched:
        return
    with _patch_lock:
        # Double-checked: another thread may have installed it while we waited.
        if _robot_account_states_patched:
            return
        from waldur_api_client.models.robot_account_states import (
            RobotAccountStates as ApiRobotAccountStates,
        )

        _original_new = ApiRobotAccountStates.__new__
        _is_int_enum = issubclass(ApiRobotAccountStates, int)
        # Monkey-patch SDK enum __new__ to tolerate both string and integer states.
        ApiRobotAccountStates.__new__ = _patched_new  # ty: ignore[invalid-assignment]
        _robot_account_states_patched = True


class ResourceRobotAccountPullTask(BackgroundPullTask):
    def pull(self, local_resource: resources_models.Resource):
        from waldur_api_client.api.marketplace_robot_accounts import (
            marketplace_robot_accounts_list,
        )

        _patch_robot_account_states()
        client = get_client_for_offering(local_resource.offering)
        remote_accounts = sync_all_pages(
            marketplace_robot_accounts_list,
            client=client,
            resource_uuid=local_resource.backend_id,
        )
        local_accounts = accounts_models.RobotAccount.objects.filter(
            resource=local_resource
        )

        # Build lookup dict upfront to avoid N+1 queries
        local_accounts_by_backend_id = {
            item.backend_id: item for item in local_accounts
        }
        local_ids = set(local_accounts_by_backend_id.keys())
        remote_ids = {item.uuid.hex for item in remote_accounts}

        new_ids = remote_ids - local_ids
        stale_ids = local_ids - remote_ids
        existing_ids = local_ids & remote_ids

        if stale_ids:
            local_accounts.filter(backend_id__in=stale_ids).delete()
            logger.info(
                f"The following robot accounts for resource [uuid={local_resource.uuid}] have been deleted: {stale_ids}"
            )

        new_accounts = [
            account for account in remote_accounts if account.uuid.hex in new_ids
        ]
        for remote_account in new_accounts:
            robot_account = accounts_models.RobotAccount.objects.create(
                resource=local_resource,
                backend_id=remote_account.uuid.hex,
                type=remote_account.type_,
                username=remote_account.username,
                keys=remote_account.keys,
            )
            # Set state to OK
            robot_account.state = RobotAccountStates.OK
            robot_account.save()

        existing_accounts = [
            account for account in remote_accounts if account.uuid.hex in existing_ids
        ]
        for remote_account in existing_accounts:
            # O(1) lookup instead of database query
            local_account = local_accounts_by_backend_id[remote_account.uuid.hex]
            modified = set()
            if local_account.type != remote_account.type_:
                local_account.type = remote_account.type_
                modified.add("type")
            if local_account.username != remote_account.username:
                local_account.username = remote_account.username
                modified.add("username")
            if local_account.keys != remote_account.keys:
                local_account.keys = remote_account.keys
                modified.add("keys")
            if modified:
                local_account.save(update_fields=modified)


class ResourceRobotAccountListPullTask(BackgroundListPullTask):
    """Pull and synchronize remote marketplace resource robot accounts.

    This task synchronizes robot account data for marketplace resources from
    remote Waldur instances, including account types, usernames, and keys.
    Runs every 60 minutes via celery beat.
    """

    name = "waldur_mastermind.marketplace_remote.pull_robot_accounts"
    pull_task = ResourceRobotAccountPullTask

    def get_pulled_objects(self):
        return (
            resources_models.Resource.objects.filter(offering__type=REMOTE_OFFERING)
            .exclude(state=ResourceStates.TERMINATED)
            .exclude(backend_id="")
        )


@shared_task
def pull_offering_robot_accounts(serialized_offering):
    """Pull robot accounts for a specific offering.

    This task pulls robot account data for all resources associated with a
    specific offering, excluding terminated resources.
    Used for targeted synchronization of a single offering's robot accounts.
    """
    offering = deserialize_instance(serialized_offering)
    resources = (
        resources_models.Resource.objects.filter(offering=offering)
        .exclude(state=ResourceStates.TERMINATED)
        .exclude(backend_id="")
    )
    for resource in resources:
        ResourceRobotAccountPullTask().delay(serialize_instance(resource))


@shared_task(
    name="waldur_mastermind.marketplace_remote.update_remote_project_permissions"
)
def update_remote_project_permissions(
    serialized_project,
    serialized_user,
    role_name,
    grant=True,
    expiration_time=None,
):
    """Update project permissions in remote Waldur instances.

    This task grants or revokes a specific role for a user on a project
    in remote Waldur instances. Used to synchronize permission changes.

    Args:
        serialized_project: Serialized project instance
        serialized_user: Serialized user instance
        role_name: Name of the role to grant/revoke
        grant: Whether to grant (True) or revoke (False) the permission
        expiration_time: Optional expiration time for the permission
    """
    try:
        project = deserialize_instance(serialized_project)
        user = deserialize_instance(serialized_user)
    except ObjectDoesNotExist:
        utils.log_permission_sync_skip_reason(serialized_project, serialized_user)
        return

    new_expiration_time = (
        dateparse.parse_datetime(expiration_time)
        if expiration_time
        else expiration_time
    )
    sync_project_permission(grant, project, role_name, user, new_expiration_time)


@shared_task(
    name="waldur_mastermind.marketplace_remote.sync_remote_project_permissions"
)
def sync_remote_project_permissions():
    """Synchronize project permissions with remote Waldur instances.

    This task ensures that project permissions are synchronized between
    local and remote Waldur instances when eduTEAMS sync is enabled.
    It creates remote projects if needed and manages user role assignments.
    Runs every 6 hours via celery beat.

    Optimization: Caches remote user UUIDs per API endpoint to avoid
    redundant lookups when the same user appears across multiple projects/offerings.
    """
    from waldur_api_client.api.projects import (
        projects_add_user,
        projects_delete_user,
        projects_list_users_list,
        projects_update_user,
    )
    from waldur_api_client.api.remote_eduteams import (
        remote_eduteams as get_remote_eduteams_user,
    )
    from waldur_api_client.errors import UnexpectedStatus
    from waldur_api_client.models.remote_eduteams_request_request import (
        RemoteEduteamsRequestRequest as RemoteEduteamsRequest,
    )
    from waldur_api_client.models.user_role_create_request import UserRoleCreateRequest
    from waldur_api_client.models.user_role_delete_request import UserRoleDeleteRequest
    from waldur_api_client.models.user_role_update_request import UserRoleUpdateRequest

    if not settings.WALDUR_AUTH_SOCIAL["ENABLE_EDUTEAMS_SYNC"]:
        return

    # Cache remote user UUIDs by (api_url, username) to avoid redundant API calls
    # when same user appears in multiple projects/offerings on the same remote instance
    remote_user_uuid_cache: dict[tuple[str, str], str] = {}

    def get_cached_remote_user_uuid(client, api_url: str, username: str) -> str | None:
        """Get remote user UUID with caching to avoid redundant API calls."""
        cache_key = (api_url, username)
        if cache_key in remote_user_uuid_cache:
            return remote_user_uuid_cache[cache_key]

        try:
            remote_user_uuid = get_remote_eduteams_user.sync(
                client=client, body=RemoteEduteamsRequest(cuid=username)
            ).uuid.hex
            remote_user_uuid_cache[cache_key] = remote_user_uuid
            return remote_user_uuid
        except (UnexpectedStatus, TransportError):
            return None

    for project, offerings in utils.get_projects_with_remote_offerings().items():
        for offering in offerings:
            local_permissions = utils.collect_local_permissions(offering, project)
            client = utils.get_client_for_offering(offering)
            api_url = RemoteServiceSecretOptions.of(offering).api_url or ""

            try:
                remote_project = utils.get_remote_project(offering, project, client)
                if not remote_project:
                    if not local_permissions:
                        logger.info(
                            f"Skipping remote project {project} synchronization in "
                            "offering {offering} because there are no users to be synced."
                        )
                    else:
                        remote_project = utils.create_remote_project(
                            offering, project, client
                        )
                        utils.push_project_users(
                            offering, project, remote_project.uuid.hex
                        )
                    continue
            except utils.ProjectEndDatePassed as e:
                logger.info(
                    "Skipping creation of remote project %s in offering %s: %s",
                    project,
                    offering,
                    e,
                )
                continue
            except rf_exceptions.ValidationError as e:
                logger.warning(
                    f"Unable to fetch remote project {project} in offering {offering}: {e}"
                )
                continue
            except (UnexpectedStatus, TransportError) as e:
                logger.warning(
                    f"Unable to create remote project {project} in offering {offering}: {e}"
                )
                continue
            else:
                remote_project_uuid = cast(UUID, remote_project.uuid).hex

            try:
                remote_permissions = sync_all_pages(
                    projects_list_users_list, client=client, uuid=remote_project_uuid
                )
            except (UnexpectedStatus, TransportError) as e:
                logger.warning(
                    f"Unable to get project permissions for project {project} in offering {offering}: {e}"
                )
                continue

            remote_user_roles = collections.defaultdict[
                str, tuple[str, datetime, str]
            ]()
            for remote_permission in remote_permissions:
                remote_user_roles[remote_permission.user_username] = (
                    remote_permission.role_name,
                    remote_permission.expiration_time,
                    remote_permission.user_uuid.hex,
                )
                # Also cache UUIDs from remote permissions to avoid lookups for existing users
                remote_user_uuid_cache[(api_url, remote_permission.user_username)] = (
                    remote_permission.user_uuid.hex
                )

            for username, (new_role, new_expiration_time) in local_permissions.items():
                # Use cached lookup - avoids API call if user was seen before
                remote_user_uuid = get_cached_remote_user_uuid(
                    client, api_url, username
                )
                if not remote_user_uuid:
                    logger.warning(
                        f"Unable to fetch remote user {username} in offering {offering}"
                    )
                    continue

                if username not in remote_user_roles:
                    try:
                        projects_add_user.sync(
                            client=client,
                            # waldur_api_client types uuid as UUID, but accepts str at runtime.
                            uuid=remote_project_uuid,  # ty: ignore[invalid-argument-type]
                            body=UserRoleCreateRequest(
                                # waldur_api_client types user as UUID, but accepts str at runtime.
                                user=remote_user_uuid,  # ty: ignore[invalid-argument-type]
                                role=new_role,
                                expiration_time=new_expiration_time,
                            ),
                        )
                    except (UnexpectedStatus, TransportError) as e:
                        logger.warning(
                            f"Unable to create permission for user [{remote_user_uuid}] "
                            f"with role {new_role} (until {new_expiration_time}) "
                            f"and project [{remote_project_uuid}] in offering [{offering}]: {e}"
                        )
                    continue

                old_role, old_expiration_time, _ = remote_user_roles[username]

                if old_role != new_role:
                    try:
                        projects_delete_user.sync_detailed(
                            client=client,
                            # waldur_api_client types uuid as UUID, but accepts str at runtime.
                            uuid=remote_project_uuid,  # ty: ignore[invalid-argument-type]
                            body=UserRoleDeleteRequest(
                                # waldur_api_client types user as UUID, but accepts str at runtime.
                                user=remote_user_uuid,  # ty: ignore[invalid-argument-type]
                                role=old_role,
                            ),
                        )
                    except (UnexpectedStatus, TransportError) as e:
                        logger.warning(
                            f"Unable to remove permission for user [{remote_user_uuid}] with role {old_role} "
                            f"and project [{remote_project_uuid}] in offering [{offering}]: {e}"
                        )
                    try:
                        projects_add_user.sync(
                            client=client,
                            # waldur_api_client types uuid as UUID, but accepts str at runtime.
                            uuid=remote_project_uuid,  # ty: ignore[invalid-argument-type]
                            body=UserRoleCreateRequest(
                                # waldur_api_client types user as UUID, but accepts str at runtime.
                                user=remote_user_uuid,  # ty: ignore[invalid-argument-type]
                                role=new_role,
                                expiration_time=new_expiration_time,
                            ),
                        )
                    except (UnexpectedStatus, TransportError) as e:
                        logger.warning(
                            f"Unable to create permission for user [{remote_user_uuid}] "
                            f"with role {new_role} (until {new_expiration_time}) "
                            f"and project [{remote_project_uuid}] in offering [{offering}]: {e}"
                        )
                    continue

                if old_expiration_time != new_expiration_time:
                    try:
                        projects_update_user.sync(
                            client=client,
                            # waldur_api_client types uuid as UUID, but accepts str at runtime.
                            uuid=remote_project_uuid,  # ty: ignore[invalid-argument-type]
                            body=UserRoleUpdateRequest(
                                # waldur_api_client types user as UUID, but accepts str at runtime.
                                user=remote_user_uuid,  # ty: ignore[invalid-argument-type]
                                role=new_role,
                                expiration_time=new_expiration_time,
                            ),
                        )
                    except (UnexpectedStatus, TransportError) as e:
                        logger.warning(
                            f"Unable to update permission for user [{remote_user_uuid}] "
                            f"with role {old_role} (until {new_expiration_time}) "
                            f"and project [{remote_project_uuid}] in offering [{offering}]: {e}"
                        )

            stale_usernames = set(remote_user_roles.keys()) - set(
                local_permissions.keys()
            )
            for username in stale_usernames:
                role_name, _, remote_user_uuid = remote_user_roles[username]
                try:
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
                except (UnexpectedStatus, TransportError) as e:
                    logger.warning(
                        f"Unable to remove permission [{role_name}] "
                        f"for user [{username}] in offering [{offering}]: {e}"
                    )


@shared_task
def sync_remote_project(serialized_request):
    """Synchronize a project update request with remote Waldur instances.

    This task processes a project update request and applies the changes
    to the corresponding remote project.

    Args:
        serialized_request: Serialized ProjectUpdateRequest instance
    """
    from waldur_api_client.errors import UnexpectedStatus

    request = deserialize_instance(serialized_request)
    try:
        utils.update_remote_project(request)
    except (UnexpectedStatus, TransportError) as exc:
        # The remote's failure, or a limit it hit: not an error of ours.
        logger.warning(
            "Unable to update remote project %s in offering %s: %s",
            request.project,
            request.offering,
            exc,
        )


@shared_task(name="waldur_mastermind.marketplace_remote.sync_resource_team")
def sync_resource_team(serialized_resource):
    """Push a remote resource's project team to the remote Waldur.

    A few requests for each member, so a large team takes longer than a web
    request may.
    """
    from waldur_api_client.errors import UnexpectedStatus

    try:
        resource = deserialize_instance(serialized_resource)
    except ObjectDoesNotExist:
        return
    try:
        with remote_call_limits(TEAM_SYNC_LIMITS):
            utils.sync_resource_team(resource)
    except utils.ProjectEndDatePassed as exc:
        logger.info("Skipping team sync of resource %s: %s", resource, exc)
    except (UnexpectedStatus, TransportError, ClientValidationError) as exc:
        logger.warning("Unable to sync the team of resource %s: %s", resource, exc)


@shared_task
def delete_remote_project(serialized_project):
    """Delete a project from remote Waldur instances.

    This task deletes a project from all remote Waldur instances where
    it exists, based on the project's backend ID.

    Args:
        serialized_project: Serialized project instance
    """
    from waldur_api_client.api.projects import projects_destroy, projects_list
    from waldur_api_client.errors import UnexpectedStatus

    _, pk = serialized_project.split(":")
    try:
        local_project = structure_models.Project.objects.get(pk=pk)
    except structure_models.Project.DoesNotExist:
        # Project has been deleted via queryset method.
        return

    backend_id = utils.get_project_backend_id(local_project)
    offering_ids = (
        resources_models.Resource.objects.filter(
            project=local_project,
            offering__type=REMOTE_OFFERING,
        )
        .values_list("offering_id", flat=True)
        .distinct()
    )
    offerings = catalog_models.Offering.objects.filter(pk__in=offering_ids)
    clients = {}

    for offering in offerings:
        remote_secrets = RemoteServiceSecretOptions.of(offering)
        if remote_secrets.api_url is None or remote_secrets.token is None:
            continue

        clients[remote_secrets.api_url] = remote_secrets.token

    for api_url, token in clients.items():
        try:
            client = get_waldur_client(api_url, token)
        except ClientValidationError:
            continue

        try:
            remote_projects = projects_list.sync(client=client, backend_id=backend_id)

            if len(remote_projects) != 1:
                continue

        except (UnexpectedStatus, TransportError) as e:
            logger.debug(
                f"Unable to get remote project (backend_id: {backend_id}): {e}"
            )
            continue

        remote_project = remote_projects[0]
        try:
            projects_destroy.sync_detailed(
                client=client,
                # waldur_api_client types uuid as UUID, but accepts str at runtime.
                uuid=cast(UUID, remote_project.uuid).hex,  # ty: ignore[invalid-argument-type]
            )
        except (UnexpectedStatus, TransportError) as e:
            logger.debug(
                f"Unable to delete remote project {remote_project.uuid} (api_url: {api_url}): {e}"
            )
            continue


@shared_task
def clean_remote_projects():
    """Clean up stale projects from remote Waldur instances.

    This task removes projects from remote Waldur instances that correspond
    to locally removed projects, helping maintain consistency.
    """
    from waldur_api_client.api.projects import projects_destroy, projects_list
    from waldur_api_client.errors import UnexpectedStatus
    from waldur_api_client.models.project_field_enum import ProjectFieldEnum

    clients = {}
    projects_backend_ids = set(
        map(
            lambda project: utils.get_project_backend_id(project),
            structure_models.Project.objects.filter(is_removed=True),
        )
    )

    for offering in catalog_models.Offering.objects.filter(
        type=REMOTE_OFFERING,
        state__in=(
            OfferingStates.ACTIVE,
            OfferingStates.PAUSED,
            OfferingStates.UNAVAILABLE,
        ),
    ):
        remote_secrets = RemoteServiceSecretOptions.of(offering)
        if remote_secrets.api_url is None or remote_secrets.token is None:
            continue

        clients[remote_secrets.api_url] = remote_secrets.token

    for api_url, token in clients.items():
        try:
            client = get_waldur_client(api_url, token)
        except ClientValidationError:
            continue

        try:
            remote_projects = sync_all_pages(
                projects_list,
                client=client,
                limits=REMOTE_PROJECTS_LIMITS,
                field=[ProjectFieldEnum.UUID, ProjectFieldEnum.BACKEND_ID],
            )
        except (UnexpectedStatus, TransportError) as e:
            logger.warning(
                "Unable to get remote projects (api_url: %s): %s", api_url, e
            )
            continue

        for remote_project in remote_projects:
            if remote_project.backend_id in projects_backend_ids:
                try:
                    projects_destroy.sync_detailed(
                        client=client, uuid=remote_project.uuid.hex
                    )
                except (UnexpectedStatus, TransportError) as e:
                    logger.debug(
                        f"Unable to delete remote project "
                        f"(backend_id: {remote_project.backend_id}, api_url: {api_url}): {e}"
                    )
                    continue


# Seconds. The callback only tells the Waldur that created the order to pull
# it, so it has to be quick; the order is pulled periodically anyway.
CALLBACK_CONNECT_TIMEOUT = 3.0
CALLBACK_TIMEOUT = 5.0
# Bounds the whole call, lookup included, which per-operation timeouts alone
# do not: a server may answer one byte at a time.
CALLBACK_SOFT_TIME_LIMIT = 10
CALLBACK_TIME_LIMIT = 15


# The stubs do not know is_background, a task attribute of Waldur's own.
@shared_task(  # ty: ignore[no-matching-overload]
    soft_time_limit=CALLBACK_SOFT_TIME_LIMIT,
    time_limit=CALLBACK_TIME_LIMIT,
    # Off the default queue: a slow callback must not hold up other tasks.
    is_background=True,
)
def trigger_order_callback(serialized_order):
    """POST to an order's callback URL to say that the order has changed.

    A Waldur that creates orders here sends its own public pull endpoint for
    the order. Order create no longer stores it; orders stored earlier, or
    imported with import_structure, may still have one. The URL is checked
    here, host addresses included, and the connection pinned to the
    addresses that passed, with no redirects and short timeouts. Only the
    status of the answer is looked at. Failures are logged and never stored
    on the order.
    """
    # Imported here so httpcore does not load at Django startup; see
    # waldur_core.core.client.
    from waldur_core.core.pinned_transport import transport_for

    try:
        order = cast(orders_models.Order, deserialize_instance(serialized_order))
    except ObjectDoesNotExist:
        return
    url = order.callback_url
    if not url:
        return
    try:
        try:
            hostname, addresses = order_callback.check_callback_url(url)
            transport = transport_for(url, {hostname: addresses})
        except (order_callback.CallbackUrlRefused, httpx.InvalidURL) as exc:
            logger.warning("Callback of order %s refused: %s", order.uuid.hex, exc)
            return
        with httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(CALLBACK_TIMEOUT, connect=CALLBACK_CONNECT_TIMEOUT),
            follow_redirects=False,
        ) as client:
            # Streamed so that the body is never read; leaving the block
            # closes the connection.
            with client.stream("POST", url) as response:
                status_code = response.status_code
    except (httpx.HTTPError, SoftTimeLimitExceeded) as exc:
        logger.warning(
            "Callback of order %s failed: %s", order.uuid.hex, type(exc).__name__
        )
        return
    logger.log(
        logging.INFO if status_code >= 300 else logging.DEBUG,
        "Callback of order %s answered with status %s.",
        order.uuid.hex,
        status_code,
    )


@shared_task(
    name="waldur_mastermind.marketplace_remote.notify_about_pending_project_update_requests"
)
def notify_about_pending_project_update_requests():
    """Notify about pending project update requests.

    This task sends email notifications to project owners about pending
    project update requests that have been waiting for more than a week.
    Runs weekly via celery beat.
    """
    week_ago = datetime.now() - timedelta(weeks=1)
    pending_project_update_requests = (
        remote_models.ProjectUpdateRequest.objects.filter(state=ReviewStates.PENDING)
        .order_by("project_id")
        .distinct("project_id")
        .filter(created__lte=week_ago)
    )

    for pending_project_update_request in pending_project_update_requests:
        owners = list(
            pending_project_update_request.project.customer.get_mailable_owners().order_by(
                "email", "id"
            )
        )
        project_url = format_homeport_link(
            "projects/{project_uuid}/marketplace-project-update-requests/",
            project_uuid=pending_project_update_request.project.uuid.hex,
        )
        context = {
            "project_update_request": pending_project_update_request,
            "project_url": project_url,
        }
        broadcast_mail(
            "marketplace_remote",
            "notification_about_pending_project_updates",
            context,
            owners,
            scope=pending_project_update_request.project,
        )


@shared_task(
    name="waldur_mastermind.marketplace_remote.notify_about_project_details_update"
)
def notify_about_project_details_update(serialized_project_update):
    """Notify about project details update completion.

    This task sends email notifications to relevant users when a project
    update request has been processed, including details about what changed.

    Args:
        serialized_project_update: Serialized project update request instance
    """
    review_request = cast(
        remote_models.ProjectUpdateRequest,
        deserialize_instance(serialized_project_update),
    )

    context = {}
    if review_request.new_description:
        context["new_description"] = review_request.new_description
        context["old_description"] = review_request.old_description
    if review_request.new_name:
        context["new_name"] = review_request.new_name
        context["old_name"] = review_request.old_name
    if review_request.new_end_date:
        context["new_end_date"] = review_request.new_end_date
        context["old_end_date"] = review_request.old_end_date
    if review_request.new_oecd_fos_2007_code:
        context["new_oecd_fos_2007_code"] = review_request.new_oecd_fos_2007_code
        context["old_oecd_fos_2007_code"] = review_request.old_oecd_fos_2007_code
    if review_request.new_is_industry:
        context["new_is_industry"] = review_request.new_is_industry
        context["old_is_industry"] = review_request.new_is_industry

    context["reviewed_by"] = review_request.reviewed_by
    context["project_url"] = format_homeport_link(
        "projects/{project_uuid}/",
        project_uuid=review_request.project.uuid.hex,
    )
    # Like the other mails: active accounts with an address and
    # notifications on, each mailed once.
    recipients = one_per_address(
        user
        for user in (review_request.reviewed_by, review_request.created_by)
        if user and user.email and user.is_active and user.notifications_enabled
    )

    broadcast_mail(
        "marketplace_remote",
        "notification_about_project_details_update",
        context,
        recipients,
        scope=review_request.project,
    )


class RemoteProjectDataPushTask(BackgroundPullTask):
    def pull(self, instance: catalog_models.Offering):
        from waldur_api_client.errors import UnexpectedStatus

        offering = instance
        project_ids = (
            resources_models.Resource.objects.filter(offering=offering)
            .exclude(state=ResourceStates.TERMINATED)
            .values_list("project_id", flat=True)
            .distinct()
        )
        for project in structure_models.Project.objects.filter(id__in=project_ids):
            try:
                logger.info("Pushing project %s data to remote Waldur", project)
                request = remote_models.ProjectUpdateRequest(
                    project=project,
                    offering=offering,
                    new_name=project.name,
                    new_description=project.description,
                    new_end_date=project.end_date,
                    new_oecd_fos_2007_code=project.oecd_fos_2007_code,
                    new_is_industry=project.is_industry,
                )
                utils.update_remote_project(request)
            except (UnexpectedStatus, TransportError) as exc:
                logger.error("Unable to push project data: %s", exc)


class RemoteProjectDataListPushTask(BackgroundListPullTask):
    """Push project data to remote Waldur instances.

    This task pushes local project data (name, description, end date, etc.)
    to remote Waldur instances for projects that have marketplace resources.
    Runs daily via celery beat.
    """

    name = "waldur_mastermind.marketplace_remote.push_remote_project_data"
    pull_task = RemoteProjectDataPushTask

    def get_pulled_objects(self):
        return catalog_models.Offering.objects.filter(type=REMOTE_OFFERING)


@shared_task(name="waldur_mastermind.marketplace_remote.remote_offerings_sync")
def remote_offerings_sync() -> None:
    """Synchronize remote offerings based on RemoteSynchronisation configurations.

    This task processes active remote synchronization configurations,
    running synchronization for each configured remote marketplace.
    Runs daily via celery beat.
    """
    for sync in remote_models.RemoteSynchronisation.objects.filter(
        is_active=True,
    ).exclude(state=remote_models.RemoteSynchronisation.States.PROCESSING):
        utils_sync_remote_offerings.RemoteSynchronisationRunner(sync).run()


class MaintenanceAnnouncementPullTask(BackgroundPullTask):
    """Pull and synchronize remote maintenance announcements for a service provider.

    This task synchronizes maintenance announcements from remote Waldur instances,
    updating local maintenance data including affected offerings and impact levels.
    """

    def pull(self, service_provider: catalog_models.ServiceProvider):
        from waldur_api_client.api.maintenance_announcements import (
            maintenance_announcements_list,
        )
        from waldur_api_client.errors import UnexpectedStatus
        from waldur_api_client.models.maintenance_announcement_state_enum import (
            MaintenanceAnnouncementStateEnum,
        )

        try:
            offering = catalog_models.Offering.objects.filter(
                customer=service_provider.customer,
                type=REMOTE_OFFERING,
                secret_options__has_keys=["api_url", "token"],
            ).first()
            if not offering:
                logger.info(
                    "No remote offerings found for service provider %s",
                    service_provider.customer.name,
                )
                return

            client = get_client_for_offering(offering)

            remote_maintenance_list = sync_all_pages(
                maintenance_announcements_list,
                client=client,
                state=[
                    MaintenanceAnnouncementStateEnum.SCHEDULED,
                    MaintenanceAnnouncementStateEnum.IN_PROGRESS,
                ],
            )

            local_maintenance_list = (
                maintenance_models.MaintenanceAnnouncement.objects.filter(
                    service_provider=service_provider
                )
            )

            local_maintenance_map = {
                item.backend_id: item
                for item in local_maintenance_list
                if item.backend_id
            }

            remote_maintenance_map = {
                item.uuid.hex: item for item in remote_maintenance_list
            }

            local_maintenance_keys = set(local_maintenance_map.keys())
            remote_maintenance_keys = set(remote_maintenance_map.keys())

            new_maintenance_keys = remote_maintenance_keys - local_maintenance_keys
            stale_maintenance_keys = local_maintenance_keys - remote_maintenance_keys
            existing_maintenance_keys = local_maintenance_keys & remote_maintenance_keys
            announcements_to_update_or_create = (
                new_maintenance_keys | existing_maintenance_keys
            )
            if stale_maintenance_keys:
                stale_maintenances = [
                    local_maintenance_map[key] for key in stale_maintenance_keys
                ]
                ids = [m.id for m in stale_maintenances]
                maintenance_models.MaintenanceAnnouncement.objects.filter(
                    id__in=ids
                ).delete()
                logger.info(
                    "Deleted stale maintenance announcements %s for service provider %s",
                    len(stale_maintenances),
                    service_provider.customer.name,
                )

            for maintenance_key in announcements_to_update_or_create:
                remote_maintenance = remote_maintenance_map[maintenance_key]
                self.update_or_create_local_maintenance(
                    service_provider, remote_maintenance
                )

        except UnexpectedStatus as exc:
            logger.exception(
                "Failed to sync maintenance announcements for service provider %s: %s",
                service_provider.customer.name,
                exc,
            )
            raise

    def update_or_create_local_maintenance(
        self, service_provider, remote_maintenance: RemoteMaintenanceAnnouncement
    ):
        """Create or update local maintenance announcement from remote data."""
        maintenance_state_map = {
            label: value for value, label in MaintenanceState.choices
        }
        defaults = {
            "name": remote_maintenance.name,
            "message": remote_maintenance.message,
            "maintenance_type": remote_maintenance.maintenance_type.value
            if remote_maintenance.maintenance_type
            else None,
            "scheduled_start": remote_maintenance.scheduled_start,
            "scheduled_end": remote_maintenance.scheduled_end,
            "actual_start": remote_maintenance.actual_start,
            "actual_end": remote_maintenance.actual_end,
            "external_reference_url": remote_maintenance.external_reference_url,
            "state": maintenance_state_map.get(remote_maintenance.state.value),
        }

        local_maintenance, created = (
            maintenance_models.MaintenanceAnnouncement.objects.update_or_create(
                service_provider=service_provider,
                backend_id=remote_maintenance.uuid.hex,
                defaults=defaults,
            )
        )

        self.sync_affected_maintenance_offerings(
            local_maintenance, remote_maintenance.affected_offerings
        )
        action = "Created" if created else "Updated"
        logger.info(
            "%s maintenance announcement '%s' for service provider %s",
            action,
            local_maintenance.name,
            service_provider.customer.name,
        )
        return local_maintenance

    @transaction.atomic
    def sync_affected_maintenance_offerings(
        self, local_maintenance, remote_affected_offerings
    ):
        """Sync affected offerings for a maintenance announcement."""
        # Also when the remote one has none left.
        local_maintenance.affected_offerings.all().delete()
        if not remote_affected_offerings:
            return

        # Collect all offering names from remote affected offerings
        offering_names = [
            remote_affected.offering_name
            for remote_affected in remote_affected_offerings
            if hasattr(remote_affected, "offering_name")
            and remote_affected.offering_name
        ]

        if not offering_names:
            logger.warning(
                "No valid offering names found for maintenance '%s'",
                local_maintenance.name,
            )
            return

        # Bulk fetch all local offerings in one query
        local_offerings_by_name = {
            offering.name: offering
            for offering in catalog_models.Offering.objects.filter(
                customer=local_maintenance.service_provider.customer,
                name__in=offering_names,
            )
        }

        # Build list of objects to create
        affected_offerings_to_create = []
        for remote_affected in remote_affected_offerings:
            if not (
                hasattr(remote_affected, "offering_name")
                and remote_affected.offering_name
            ):
                logger.warning(
                    "Cannot identify remote offering for maintenance '%s': no offering_name",
                    local_maintenance.name,
                )
                continue

            local_offering = local_offerings_by_name.get(remote_affected.offering_name)
            if not local_offering:
                logger.warning(
                    "Cannot sync affected offering '%s' for maintenance '%s': offering not found locally",
                    remote_affected.offering_name,
                    local_maintenance.name,
                )
                continue

            affected_offerings_to_create.append(
                maintenance_models.MaintenanceAnnouncementOffering(
                    maintenance=local_maintenance,
                    offering=local_offering,
                    impact_level=getattr(remote_affected, "impact_level", 2),
                    impact_description=getattr(
                        remote_affected, "impact_description", ""
                    ),
                )
            )

        # Bulk create all affected offerings
        if affected_offerings_to_create:
            maintenance_models.MaintenanceAnnouncementOffering.objects.bulk_create(
                affected_offerings_to_create
            )


class MaintenanceAnnouncementListPullTask(BackgroundListPullTask):
    pull_task = MaintenanceAnnouncementPullTask

    def get_pulled_objects(self):
        """Get service providers that have remote offerings to sync maintenance from."""
        remote_offering_customers = catalog_models.Offering.objects.filter(
            type=REMOTE_OFFERING, secret_options__has_keys=["api_url", "token"]
        ).values_list("customer_id", flat=True)
        return catalog_models.ServiceProvider.objects.filter(
            customer_id__in=remote_offering_customers
        ).distinct()


@shared_task(name="waldur_mastermind.marketplace_remote.pull_maintenance_announcements")
def pull_maintenance_announcements():
    """Pull and synchronize remote maintenance announcements.

    This task synchronizes maintenance announcements from remote Waldur instances,
    Runs every 60 minutes via celery beat.
    """
    MaintenanceAnnouncementListPullTask().run()
