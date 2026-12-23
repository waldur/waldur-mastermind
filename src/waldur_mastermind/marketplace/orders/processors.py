import logging
from typing import TYPE_CHECKING, Any

from django.db import models as django_models
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers, status
from rest_framework.reverse import reverse

from waldur_mastermind.common import utils as common_utils
from waldur_mastermind.marketplace.catalog import offering_checks
from waldur_mastermind.marketplace.catalog.limits import derived_limit_inputs
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders.previews import Preview
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources.limits import validate_limits

logger = logging.getLogger(__name__)


def get_order_post_data(order, fields):
    if not order.offering.scope:
        raise serializers.ValidationError(
            "Offering is invalid: it does not have a scope."
        )
    project_url = reverse("project-detail", kwargs={"uuid": order.project.uuid})
    service_settings_url = reverse(
        "servicesettings-detail", kwargs={"uuid": order.offering.scope.uuid}
    )
    return dict(
        service_settings=service_settings_url,
        project=project_url,
        **copy_attributes(fields, order),
    )


def copy_attributes(fields, order):
    """
    Copy valid attributes from order.
    """
    payload = dict()
    for field in fields:
        if field in order.attributes:
            payload[field] = order.attributes.get(field)
    return payload


class BaseOrderProcessor:
    def __init__(self, order: orders_models.Order, preview: Preview | None = None):
        self.order = order
        # Set when the order is only previewed (see orders.previews).
        self.preview = preview

    def process_order(self, user):
        """
        This method is called after order has been approved.
        """
        raise NotImplementedError()

    def validate_order(self, request):
        """
        This method receives request object, and raises
        validation error if provided order is invalid.
        It is called after order has been created but before it is submitted.
        """
        raise NotImplementedError()

    def skip_in_preview(self, check: str) -> bool:
        """Whether to leave out ``check`` because the order is only being
        previewed, naming it among the preview's skipped checks if so.

        For checks that call the backend: a preview is free to repeat, so it
        must not cost the provider's cloud a live call each time. The order
        placed for real runs them. The processor is given the ``Preview``
        when the order is only previewed.
        """
        return self.preview is not None and self.preview.skip(check)


class AbstractCreateResourceProcessor(BaseOrderProcessor):
    def process_order(self, user):
        # scope can be a reference to a different object or a string representing
        # unique key of a scoped object, e.g. remote UUID
        resource = self.order.resource

        scope = self.send_request(user)
        backend_metadata = {}
        endpoints = []
        if isinstance(scope, dict) and scope["response_type"] == "metadata":
            backend_metadata = scope.get("backend_metadata") or backend_metadata
            endpoints = scope.get("endpoints") or endpoints
            scope = scope["backend_id"]

        with transaction.atomic():
            resource.backend_metadata = backend_metadata
            if isinstance(scope, str):
                resource.backend_id = scope
            elif isinstance(scope, django_models.Model):
                resource.scope = scope
            # Only these: the resource was read before the provider's call, and
            # staff may have paused it, say, since.
            resource.save(
                update_fields=[
                    "backend_metadata",
                    "backend_id",
                    "content_type",
                    "object_id",
                ]
            )
            for endpoint in endpoints:
                name = endpoint.get("name")
                url = endpoint.get("url")
                if name is None or url is None:
                    continue
                # The backend already holds the resource, so an endpoint that
                # is not a valid backend URL, or lies outside the provider's
                # allowed domains, is dropped rather than failing the order.
                try:
                    offering_checks.check_endpoint_url(resource.offering, url)
                except serializers.ValidationError as error:
                    logger.warning(
                        "Endpoint %s of resource %s is not stored: %s",
                        url,
                        resource.uuid,
                        error.detail,
                    )
                    continue
                resources_models.ResourceAccessEndpoint.objects.create(
                    name=name, url=url, resource=resource
                )

            if (
                not scope
                or isinstance(scope, str)
                or isinstance(
                    scope, resources_models.Resource
                )  # Managed Rancher Cluster case
            ):
                orders_services.complete_order(
                    order_or_resource=self.order,
                    order_type=self.order.type,
                )

    def send_request(self, user):
        """
        This method should send request to backend.
        """
        raise NotImplementedError


class CreateResourceProcessor(AbstractCreateResourceProcessor):
    """
    This class implements order processing using internal API requests.

    Order validation flow looks as following:
    1) Convert order to HTTP POST request data expected by DRF serializer.
    2) Pass request data to serializer and check if data is valid.

    Order processing flow looks as following:
    1) Convert order to HTTP POST request data expected by DRF serializer.
    2) Issue internal API request to DRF viewset.
    3) Extract Django model for created resource from HTTP response.
    4) Create marketplace resource object from order and plugin resource.
    5) Store link from order to the resource.

    Therefore, this class implements template method design pattern.
    """

    def validate_order(self, request):
        post_data = self.get_post_data()
        serializer_class = self.get_serializer_class()
        if serializer_class:
            context = {"request": request, "skip_permission_check": True}
            serializer = serializer_class(data=post_data, context=context)
            serializer.is_valid(raise_exception=True)

    def send_request(self, user):
        post_data = self.get_post_data()
        view = self.get_viewset().as_view({"post": "create"})
        response = common_utils.create_request(view, user, post_data)
        if response.status_code != status.HTTP_201_CREATED:
            raise serializers.ValidationError(response.data)

        if response.data:
            return self.get_scope_from_response(response)

    def get_serializer_class(self):
        """
        This method should return DRF serializer class which
        validates request data to provision new resources.
        """
        return None

    def get_viewset(self):
        """
        This method should return DRF viewset class which
        processes request to provision new resources.
        """
        raise NotImplementedError

    def get_post_data(self):
        """
        This method converts order to request data expected by DRF serializer.
        """
        raise NotImplementedError

    def get_scope_from_response(self, response):
        """
        This method extracts Django model from response returned by DRF viewset.
        """
        raise NotImplementedError


class AbstractUpdateResourceProcessor(BaseOrderProcessor):
    if TYPE_CHECKING:
        # Of the subclasses whose orders end in validate_request.
        def get_post_data(self) -> Any: ...
        def get_serializer_class(self) -> Any: ...

    def fail_limit_update(self, error_message) -> None:
        """Fail the limit update or renewal order with ``error_message``.

        Plugin processors call it from ``update_limits_process`` when the
        backend cannot take the new limits.
        """
        orders_services.fail_order(
            order_or_resource=self.order,
            error_message=str(error_message),
            limit_update=True,
            skip_if_finished=True,
        )

    def is_update_limit_order(self):
        """Checks if the order is for updating resource limits."""
        return "old_limits" in self.order.attributes

    def is_renewal_order(self):
        """Checks if the order is for renewing a prepaid resource."""
        return self.order.attributes.get("action") == "renew"

    def is_update_options_order(self):
        """Checks if the order is for updating resource options."""
        return "new_options" in self.order.attributes

    def is_release_change_order(self):
        """Checks if the order moves the resource to another release."""
        return self.order.is_release_change

    def validate_order(self, request):
        if self.is_update_limit_order() or self.is_renewal_order():
            # For both limit updates and renewals, we must validate the final
            # limits. Every such order passes here before it is priced and
            # saved, so the limits the server derives are stored on it here.
            resource = self.order.resource
            attributes = fallback = None
            new_options = self.order.attributes.get("new_options")
            if new_options:
                # The order changes a formula input: derive from the new
                # value, not the one the resource still holds.
                attributes = derived_limit_inputs(resource, new_options)
                fallback = resource.limits
            self.order.limits = validate_limits(
                self.order.limits,
                self.order.offering,
                resource,
                plan=self.order.plan,
                attributes=attributes,
                fallback=fallback,
            )
            return

        if self.is_release_change_order():
            # Checked against the offering's release rules when placed; there
            # is no backend request to validate.
            return

        # Fallback for plan switch and other generic updates
        self.validate_request(request)

    def validate_request(self, request):
        post_data = self.get_post_data()
        serializer_class = self.get_serializer_class()
        if serializer_class:
            context = {"request": request, "skip_permission_check": True}
            serializer = serializer_class(data=post_data, context=context)
            serializer.is_valid(raise_exception=True)

    def process_order(self, user):
        """
        Process an UPDATE order, dispatching to the correct handler based on attributes.
        Handles:
        1. Prepaid resource renewals (end_date + optional limit changes).
        2. Standard resource limit updates.
        3. Release changes, left executing unless the processor carries them out.
        4. Option changes.
        5. Plan switches.
        """
        # Renewal is a specific type of limit update, so check for it first.
        if self.is_renewal_order():
            self._process_renewal_or_limit_update(user, is_renewal=True)
        elif self.is_update_limit_order():
            self._process_renewal_or_limit_update(user, is_renewal=False)
        elif self.is_release_change_order():
            # A release change is an option change too, so it is told apart
            # first: completing it the way other option changes complete
            # would record a release that nothing has moved the resource to.
            self._process_release_change(user)
        elif self.is_update_options_order():
            self._process_options_update(user)
        else:
            # Fallback to the original plan switch logic
            self._process_plan_switch(user)

    def _process_renewal_or_limit_update(self, user, is_renewal=False):
        """
        Unified handler for processing both renewals and limit updates.
        """
        # Validate renewal duration constraints from the offering component
        if is_renewal:
            raw_extension_months = self.order.attributes.get("extension_months")
            if raw_extension_months is not None:
                try:
                    extension_months = int(raw_extension_months)
                except (TypeError, ValueError):
                    extension_months = None
            else:
                extension_months = None
            if extension_months is not None:
                resource = self.order.resource
                for component in resource.offering.components.filter(is_prepaid=True):
                    min_dur = component.min_renewal_duration
                    max_dur = component.max_renewal_duration
                    step = component.renewal_duration_step or 1

                    if min_dur is not None and extension_months < min_dur:
                        self.fail_limit_update(
                            _(
                                "Renewal of {d} months is less than the minimum "
                                "of {min} months for component '{name}'."
                            ).format(
                                d=extension_months,
                                min=min_dur,
                                name=component.name,
                            ),
                        )
                        return

                    if max_dur is not None and extension_months > max_dur:
                        self.fail_limit_update(
                            _(
                                "Renewal of {d} months exceeds the maximum "
                                "of {max} months for component '{name}'."
                            ).format(
                                d=extension_months,
                                max=max_dur,
                                name=component.name,
                            ),
                        )
                        return

                    if step > 1:
                        base = min_dur or 0
                        if (extension_months - base) % step != 0:
                            self.fail_limit_update(
                                _(
                                    "Renewal of {d} months is not a valid step for "
                                    "component '{name}' (step={step}, base={base})."
                                ).format(
                                    d=extension_months,
                                    name=component.name,
                                    step=step,
                                    base=base,
                                ),
                            )
                            return

        try:
            # The underlying `update_limits_process` method in the plugin-specific
            # processor will handle the backend call. It might need to be
            # aware of the renewal context for specific plugins.
            done = self.update_limits_process(user)
        except Exception as e:
            self.fail_limit_update(str(e) or str(type(e)))
            return

        if done:
            # Synchronous renewals and limit updates settle through the same
            # coordinator as asynchronous ones.
            orders_services.complete_order(order_or_resource=self.order, actor=user)

    def _process_plan_switch(self, user):
        """
        Original logic for handling plan switches.
        """
        resource = self.get_resource()
        if not resource:
            raise serializers.ValidationError("Resource is not found.")

        # This method in the subclass will call the backend
        done = self.send_request(user)

        if done:
            try:
                orders_services.complete_order(order_or_resource=self.order, actor=user)
            except Exception as e:
                orders_services.fail_order(
                    order_or_resource=self.order,
                    error_message=str(e),
                    skip_if_finished=True,
                )
                logger.error(
                    f"Error switching plan for resource {self.order.resource.name}. "
                    f"Order ID: {self.order.pk}. "
                    f"Exception: {e}."
                )

    def _process_options_update(self, user):
        """
        Process an UPDATE order for resource options through orders.services.complete_order.
        """
        try:
            orders_services.complete_order(order_or_resource=self.order, actor=user)
        except Exception as e:
            orders_services.fail_order(
                order_or_resource=self.order,
                error_message=str(e),
                skip_if_finished=True,
            )
            logger.error(
                f"Error updating options for resource {self.order.resource.name}. "
                f"Order ID: {self.order.pk}. "
                f"Exception: {str(e)}."
            )

    def release_change_process(self, user) -> bool:
        """Carry out a release change; True when it is done.

        Nothing in Waldur upgrades what a resource runs, so by default the
        order stays executing until the provider, or its agent, reports it
        done or erred. A processor whose backend can change the release
        itself overrides this.
        """
        return False

    def _process_release_change(self, user):
        if not self.release_change_process(user):
            return
        try:
            orders_services.complete_order(order_or_resource=self.order, actor=user)
        except Exception as e:
            orders_services.fail_order(
                order_or_resource=self.order,
                error_message=str(e),
                skip_if_finished=True,
            )
            logger.error(
                f"Error changing the release of resource {self.order.resource.name}. "
                f"Order ID: {self.order.pk}. "
                f"Exception: {e}."
            )

    def send_request(self, user):
        """This method should send request to backend for plan switches."""
        raise NotImplementedError

    def get_resource(self):
        """This method should return related resource of order."""
        return self.order.resource

    def update_limits_process(self, user):
        """
        This method implements limits update processing for both standard
        limit changes and renewals. It should return True if the sync operation
        has been successfully completed and return False or None if an async
        operation has been scheduled.
        """
        raise NotImplementedError


class UpdateScopedResourceProcessor(AbstractUpdateResourceProcessor):
    def get_resource(self):
        return self.order.resource.scope

    def send_request(self, user):
        view = self.get_view()
        payload = self.get_post_data()
        response = common_utils.create_request(view, user, payload)
        if response.status_code != status.HTTP_202_ACCEPTED:
            raise serializers.ValidationError(response.data)

        # we expect all children to implement async update process, which will set state of resource back to OK
        return False

    def get_serializer_class(self):
        """
        This method should return DRF serializer class which
        validates request data to update existing resource.
        """
        return None

    def get_view(self):
        """
        This method should return DRF viewset class which
        processes request to change existing resource.
        """
        raise NotImplementedError

    def get_post_data(self):
        """
        This method converts order to request data expected by DRF serializer.
        """
        raise NotImplementedError


class AbstractDeleteResourceProcessor(BaseOrderProcessor):
    def validate_order(self, request):
        pass

    def get_resource(self):
        """
        This method should return related resource of order.
        """
        return self.order.resource

    def send_request(self, user, resource):
        """
        This method should send request to backend.
        """
        raise NotImplementedError

    def process_order(self, user):
        resource = self.get_resource()
        if not resource:
            done = True
        else:
            done = self.send_request(user, resource)

        if done:
            orders_services.complete_order(order_or_resource=self.order)


class DeleteScopedResourceProcessor(AbstractDeleteResourceProcessor):
    viewset = NotImplementedError

    def get_resource(self):
        return self.order.resource.scope

    def validate_order(self, request):
        action = self._get_action()
        resource = self.get_resource()
        if resource:
            self.get_viewset()().validate_object_action(action, resource)

    def send_request(self, user, resource):
        delete_attributes = self.order.attributes
        action = self._get_action()
        view = self.get_viewset().as_view({"delete": action})
        # Delete resource processor operates with scoped resources

        response = common_utils.delete_request(
            view, user, uuid=resource.uuid.hex, query_params=delete_attributes
        )
        if response.status_code not in (
            status.HTTP_204_NO_CONTENT,
            status.HTTP_202_ACCEPTED,
        ):
            raise serializers.ValidationError(response.data)
        return response.status_code == status.HTTP_204_NO_CONTENT

    def get_viewset(self):
        """
        This method should return DRF viewset class which
        processes request to delete existing resource.
        """
        return self.viewset

    def _get_action(self):
        delete_attributes = self.order.attributes
        action = delete_attributes.get("action", "destroy")
        return action if hasattr(self.get_viewset(), action) else "destroy"


class BaseCreateResourceProcessor(CreateResourceProcessor):
    """
    Abstract base class to adapt resource provisioning endpoints to marketplace API.
    """

    viewset = NotImplementedError
    fields = NotImplementedError

    @classmethod
    def get_viewset(cls):
        return cls.viewset

    def get_fields(self):
        """
        Get list of valid attribute names to be copied from order to
        resource provisioning request.
        """
        return self.fields

    @classmethod
    def get_resource_model(cls):
        """
        Get resource model used by viewset from its queryset.
        """
        return cls.get_viewset().queryset.model

    def get_serializer_class(self):
        """
        Use create_serializer_class if it is defined. Otherwise fallback to standard serializer class.
        """
        viewset = self.get_viewset()
        return getattr(viewset, "create_serializer_class", None) or getattr(
            viewset, "serializer_class"
        )

    def get_post_data(self):
        return get_order_post_data(self.order, self.get_fields())

    def get_scope_from_response(self, response):
        return self.get_resource_model().objects.get(uuid=response.data["uuid"])


class BasicCreateResourceProcessor(AbstractCreateResourceProcessor):
    def send_request(self, user):
        pass

    def validate_order(self, request):
        pass


class BasicDeleteResourceProcessor(AbstractDeleteResourceProcessor):
    def send_request(self, user, resource) -> bool:
        return True


class BasicUpdateResourceProcessor(AbstractUpdateResourceProcessor):
    def send_request(self, user) -> bool:
        return True

    def validate_request(self, request):
        pass

    def update_limits_process(self, user) -> bool:
        return True
