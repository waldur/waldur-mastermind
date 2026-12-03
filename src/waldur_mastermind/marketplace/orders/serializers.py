import copy
import datetime
import logging
from collections.abc import Callable
from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import (
    ValidationError,
)
from django.db import transaction
from django.db.models import (
    Manager,
    QuerySet,
)
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.drainage import set_override
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_core.configuration import config
from waldur_core.core import serializers as core_serializers
from waldur_core.core.fields import NaturalChoiceField
from waldur_core.core.models import (
    NAME_LENGTH,
)
from waldur_core.core.permissions import has_support_access
from waldur_core.permissions import models as permission_models
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.structure import models as structure_models
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure import utils as structure_utils
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.common.exceptions import TransactionRollback
from waldur_mastermind.common.serializers import (
    get_hidden_options,
    get_submitted_secrets,
    strip_hidden_options,
    strip_non_input_options,
    validate_options,
)
from waldur_mastermind.marketplace import (
    billing_mode,
    model_lists,
    order_callback,
    plugins,
)
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.options import (
    derived_limits,
    k8s_sites,
    network_options,
)
from waldur_mastermind.marketplace.catalog.serializers import (
    validate_prepaid_duration_against_component,
    validate_private_offering,
    validate_public_offering,
)
from waldur_mastermind.marketplace.catalog.utils import validate_attributes
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderFlowChoices,
    OrderStates,
    OrderStatesType,
    OrderTypes,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_flow_description
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import unique_options as orders_unique_options
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders.option_changes import clean_option_change
from waldur_mastermind.marketplace.orders.processors import CreateResourceProcessor
from waldur_mastermind.marketplace.orders.utils import check_pending_order_exists
from waldur_mastermind.marketplace.plugins import manager
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import option_references, option_secrets
from waldur_mastermind.marketplace.resources import permissions as resources_permissions

# The smallest price step, used to render prices with a fixed number of places.
from waldur_mastermind.marketplace.resources.item_serializers import BaseItemSerializer
from waldur_mastermind.marketplace.resources.limits import validate_limits
from waldur_mastermind.marketplace.resources.option_secret_serializers import (
    ResourceOptionSecretStatusSerializer,
    serialize_secret_statuses,
)
from waldur_mastermind.marketplace.resources.utils import validate_end_date
from waldur_mastermind.marketplace.shared.fields import LimitValueField
from waldur_mastermind.marketplace.usage import spending_limits
from waldur_mastermind.marketplace.usage.spending_limit_serializers import (
    SpendingLimitsField,
)
from waldur_mastermind.marketplace.utils import parse_date

PRICE_QUANTUM = Decimal(1).scaleb(-common_mixins.PRICE_DECIMAL_PLACES)

logger = logging.getLogger(__name__)


class BaseOrderSerializer(BaseItemSerializer):
    class Meta(BaseItemSerializer.Meta):
        model = orders_models.Order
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


def offering_requires_start_date(offering: catalog_models.Offering) -> bool:
    """Orders for new resources of the offering must carry a start date.

    The start date field is dropped from the order serializers when the
    deployment switch is off, so the offering option is honoured only then.
    """
    return bool(
        config.ENABLE_ORDER_START_DATE
        and (offering.plugin_options or {}).get("is_order_start_date_required")
    )


class OrderUpdateSerializer(BaseOrderSerializer):
    class Meta(BaseOrderSerializer.Meta):
        fields = ("limits", "attributes", "start_date")
        protected_fields = ()

    def validate_attributes(self, attributes):
        validate_attributes(attributes, self.instance.offering.category)
        return attributes

    def validate(self, attrs):
        if (
            "start_date" in attrs
            and not attrs["start_date"]
            and self.instance.type == OrderTypes.CREATE
            and offering_requires_start_date(self.instance.offering)
        ):
            raise serializers.ValidationError(
                {"start_date": _("Start date is required.")}
            )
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
                attrs["attributes"] = k8s_sites.check_k8s_clusters(
                    options, attrs["attributes"], self.instance.project
                )
                attrs["attributes"] = option_references.check_resource_references(
                    options,
                    attrs["attributes"],
                    self.instance.project,
                    provider=self.instance.offering.customer,
                    user=getattr(self.context.get("request"), "user", None),
                    stored=self.instance.attributes,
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
            attrs["attributes"] = orders_utils.keep_renewal_order_attributes(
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
                attributes=catalog_limits.derived_limit_inputs(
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
        if orders_permissions.may_lower_increase_only_limits(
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
        catalog_limits.validate_limit_increase_only(
            order.resource, checked, plan=order.plan
        )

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
                self.instance,
                new_options,
                lock=False,
                user=getattr(self.context.get("request"), "user", None),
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
        changed = catalog_limits.changed_derived_inputs(resource, new_options)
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
        orders_utils.validate_order(edited, self.context["request"])

    def _validate_unique_options(self, attributes):
        # An edited create order also sets its resource's options (see
        # copy_order_options_to_resource), so both kinds are checked.
        order = self.instance
        if order.type != OrderTypes.CREATE:
            return
        orders_utils.validate_unique_order_values(
            order.offering,
            attributes,
            exclude_resource=order.resource,
            exclude_order=order,
        )

    def update(self, instance, validated_data):
        with transaction.atomic():
            # As approval does: an edit checked against a pending order must
            # not write it back once approval has moved it on.
            locked = orders_models.Order.objects.select_for_update(of=("self",)).get(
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
                orders_unique_options.lock_offering_for_unique_options(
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
                    clean_option_change(
                        instance,
                        new_options,
                        user=getattr(self.context.get("request"), "user", None),
                    )
            limits_changed = (
                "limits" in validated_data
                and validated_data["limits"] != instance.limits
            )
            # A limit change is quoted from the day it starts.
            start_date_changed = (
                instance.is_limit_change
                and "start_date" in validated_data
                and validated_data["start_date"] != instance.start_date
            )
            order = super().update(instance, validated_data)
            if limits_changed or start_date_changed:
                # Derived limits may have moved with an edited input. A limit
                # change is quoted again, so its recorded lines follow the cost.
                order.init_cost()
                order.save(update_fields=["cost", "old_cost", "attributes"])
            if order.type == OrderTypes.CREATE and "attributes" in validated_data:
                orders_utils.copy_order_options_to_resource(order)
                orders_utils.copy_order_attributes_to_resource(order)
                option_secrets.store_submitted_secrets(
                    order.resource,
                    getattr(self, "_option_secrets", None),
                    self.context["request"].user,
                )
            return order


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
                attributes = k8s_sites.check_k8s_clusters(
                    options, attributes, order.project
                )
                attributes = option_references.check_resource_references(
                    options,
                    attributes,
                    order.project,
                    provider=order.offering.customer,
                    stored=order.attributes,
                )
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
        orders_unique_options.lock_offering_for_unique_options(
            order.offering,
            (order.offering.options or {}).get("options"),
            (order.offering.resource_options or {}).get("options"),
        )
        orders_utils.validate_unique_order_values(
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
    page_loaders: list[Callable[[list[orders_models.Order]], None]] = []

    @classmethod
    def load_page(cls, orders: list[orders_models.Order]) -> None:
        statuses = option_secrets.load_secret_statuses(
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
            "auto_approved_by_customer_rule",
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
            "auto_approved_by_rule_scope",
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
    def get_option_secrets(self, order: orders_models.Order):
        statuses = getattr(order, "option_secret_statuses", None)
        if statuses is None:
            if not order.resource_id:
                return {}
            statuses = option_secrets.load_secret_statuses(
                [(order.resource_id, order.offering)]
            )[order.resource_id]
        return serialize_secret_statuses(statuses)

    auto_approved_by_rule_uuid = serializers.SerializerMethodField(
        help_text="The auto-approval rule that approved the order: the "
        "project's or the organization's, as auto_approved_by_rule_scope says."
    )
    auto_approved_by_rule_scope = serializers.SerializerMethodField(
        help_text="Whose auto-approval rule approved the order: 'project' or "
        "'customer'; null when no rule did."
    )
    auto_approved_cost_limit_snapshot = serializers.ReadOnlyField(allow_null=True)

    @staticmethod
    def _auto_approval_rule(obj):
        return obj.auto_approved_by_rule or obj.auto_approved_by_customer_rule

    @extend_schema_field(serializers.BooleanField())
    def get_auto_approved(self, obj) -> bool:
        return (
            obj.auto_approved_by_rule_id is not None
            or obj.auto_approved_by_customer_rule_id is not None
        )

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_auto_approved_by_rule_uuid(self, obj):
        rule = self._auto_approval_rule(obj)
        return rule.uuid.hex if rule else None

    @extend_schema_field(
        serializers.ChoiceField(choices=["project", "customer"], allow_null=True)
    )
    def get_auto_approved_by_rule_scope(self, obj):
        if obj.auto_approved_by_rule_id is not None:
            return "project"
        if obj.auto_approved_by_customer_rule_id is not None:
            return "customer"
        return None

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
        help_text=(
            "Cost estimate for the new limits. For a renewal it is what the "
            "order charges. For a limit change of prepaid components quoted on "
            "the order (attributes.cost_lines) it is the one-off prepaid charge "
            "plus the estimated change of the recurring cost of the other "
            "components; old_cost_estimate is then 0."
        ),
    )
    # The model property is an exact Decimal, but the schema has always declared a
    # number. Left to ModelSerializer, the Decimal rendered as a string whenever the
    # creation-time snapshot existed and as a number when it did not, so the type
    # depended on the order's history and broke clients generated from the schema.
    old_cost_estimate = serializers.FloatField(
        read_only=True,
        help_text=(
            "Cost estimate for the old limits, snapshotted when the order was "
            "created. 0 for a limit change of prepaid components quoted on the "
            "order, whose new_cost_estimate is what it charges."
        ),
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

    def get_can_terminate(self, order: orders_models.Order) -> bool:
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
        model = orders_models.Order
        fields = ("error_message", "error_traceback", "consumer_rejection_comment")


class OrderProviderRejectionSerializer(
    serializers.ModelSerializer, core_serializers.AugmentedSerializerMixin
):
    class Meta:
        model = orders_models.Order
        fields = ("provider_rejection_comment",)


def validate_order(order: orders_models.Order, request):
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

    orders_utils.validate_order(order, request)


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
    slug_model = resources_models.Resource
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
        model = orders_models.Order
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
        return orders_models.Order(
            project=validated_data["project"], offering=validated_data["offering"]
        ).generate_slug()

    def get_slug_permission_scope(self, attrs):
        return (
            resources_models.Resource(
                project=attrs["project"], offering=attrs["offering"]
            ),
            resources_permissions.RESOURCE_SLUG_PERMISSION_SOURCES,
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
        offering: catalog_models.Offering = validated_data["offering"]
        # Re-check under the lock, which @transaction.atomic holds until the
        # resource is written: another order may have taken a unique value
        # since validate() ran.
        orders_unique_options.lock_offering_for_unique_options(
            offering,
            (offering.options or {}).get("options"),
            (offering.resource_options or {}).get("options"),
        )
        self._validate_unique_options(offering, validated_data.get("attributes") or {})
        return self._create(validated_data)

    def _validate_unique_options(self, offering, attributes):
        orders_utils.validate_unique_order_values(offering, attributes)

    def _create(self, validated_data):
        request = self.context["request"]
        resource = self.build_resource(validated_data)
        resource.save()

        order = self.build_order(validated_data, resource)
        validate_order(order, request)
        self.quotas_validate(order)
        order.init_cost()
        order.save()
        option_secrets.store_submitted_secrets(
            resource, getattr(self, "_option_secrets", None), request.user
        )
        return order

    def build_resource(self, validated_data) -> resources_models.Resource:
        """The resource the order creates, priced and unsaved.

        Pricing it asks the cost policies whether a new resource may be
        created, so a blocking policy raises here.
        """
        request = self.context["request"]
        project: structure_models.Project = validated_data["project"]
        attributes = validated_data.get("attributes", {})
        resource = resources_models.Resource(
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
        resource.options = orders_utils.resource_options_from_attributes(
            validated_data["offering"], attributes
        )
        return resource

    def build_order(
        self, validated_data, resource: resources_models.Resource
    ) -> orders_models.Order:
        """The create order for ``resource``, unvalidated and unsaved."""
        return orders_models.Order(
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

    def quotas_validate(self, order: orders_models.Order):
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
        offering: catalog_models.Offering = attrs["offering"]
        project: structure_models.Project = attrs["project"]
        attributes = attrs.get("attributes", {})
        accepting_tos = attrs.get("accepting_terms_of_service", False)

        # A cluster in the project's VPCs: checked against this project, and
        # stored with the VPCs' sites, networks and offerings filled in.
        attributes = k8s_sites.check_k8s_clusters(
            (offering.options or {}).get("options"), attributes, project
        )
        # References to existing resources: checked against this project or
        # its organization, and stored with the resources' names.
        attributes = option_references.check_resource_references(
            (offering.options or {}).get("options"),
            attributes,
            project,
            provider=offering.customer,
            user=request.user,
        )
        if "attributes" in attrs:
            attrs["attributes"] = attributes

        # Execute Validation Blocks
        refusal = plugins.manager.get_order_refusal(offering)
        if refusal:
            raise ValidationError({"offering": refusal})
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
            resources_models.Resource.objects.filter(project=project, offering=offering)
            .exclude(state=resources_models.Resource.States.TERMINATED)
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
            resources_models.Resource.objects.filter(
                project=project,
                offering=offering,
            )
            .exclude(state=resources_models.Resource.States.TERMINATED)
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
        prepaid_components: QuerySet[catalog_models.OfferingComponent],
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
        if order_start_date and end_date <= order_start_date:
            # A term that ends before it starts has nothing to charge.
            raise ValidationError(
                {
                    "attributes.end_date": _(
                        "End date must be after the order's start date."
                    )
                }
            )

        # Rule 2: Validate duration against component constraints. The length
        # the client chose is the contract where it is stated: the browser
        # computes end_date from its *local* today, so east of UTC an evening
        # order arrives as N months + 1 day, which the date-derived count would
        # round up to N + 1 and reject against a max of N. Pricing counts the
        # calendar months to the end date (prepaid_term_months).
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
            if order_start_date:
                # Both dates are known: the stated length must be what they
                # span, as a client builds the end date (start + N months,
                # clamped at a month end), within a day either way.
                expected = order_start_date + relativedelta(months=duration_in_months)
                if abs((end_date - expected).days) > 1:
                    raise ValidationError(
                        {
                            "attributes.prepaid_duration_months": _(
                                "The stated length does not match the months "
                                "from the start date to the end date."
                            )
                        }
                    )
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
            if offering_requires_start_date(attrs["offering"]):
                raise serializers.ValidationError(
                    {"start_date": _("Start date is required.")}
                )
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
        model = orders_models.Order
        fields = ("attachment",)


class OrderUUIDSerializer(serializers.Serializer):
    order_uuid = serializers.UUIDField(
        read_only=True, help_text="UUID of the created or updated order"
    )


class OrderBackendIDSerializer(serializers.ModelSerializer):
    backend_id = serializers.CharField(write_only=True, required=True, max_length=255)

    class Meta:
        model = orders_models.Order
        fields = ("backend_id",)


class OrderPeriodUsageSerializer(serializers.Serializer):
    type = serializers.CharField(read_only=True, help_text="Component type")
    usage = serializers.FloatField(
        read_only=True,
        help_text="Usage summed since the resource was created, counting each "
        "billing period with its highest reported usage",
    )


class ProjectOrderAutoApprovalSerializer(serializers.HyperlinkedModelSerializer):
    project = serializers.HyperlinkedRelatedField(
        view_name="project-detail",
        lookup_field="uuid",
        queryset=structure_models.Project.available_objects.all(),
    )
    monthly_cost_limit = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text="Orders whose estimated monthly cost is at most this are "
        "approved on the consumer side. Termination orders count as costing "
        "nothing, so every termination is approved while the rule is enabled.",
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
        model = orders_models.ProjectOrderAutoApproval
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
            and orders_models.ProjectOrderAutoApproval.objects.filter(
                project=project
            ).exists()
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


class CustomerOrderAutoApprovalSerializer(serializers.HyperlinkedModelSerializer):
    customer = serializers.HyperlinkedRelatedField(
        view_name="customer-detail",
        lookup_field="uuid",
        queryset=structure_models.Customer.objects.all(),
    )
    monthly_cost_limit = serializers.DecimalField(
        max_digits=22,
        decimal_places=10,
        help_text="Orders whose estimated monthly cost is at most this are "
        "approved on the consumer side. Termination orders count as costing "
        "nothing, so every termination is approved while the rule is enabled.",
    )
    customer_name = serializers.ReadOnlyField(source="customer.name")
    customer_uuid = serializers.ReadOnlyField(source="customer.uuid")
    created_by_uuid = serializers.ReadOnlyField(source="created_by.uuid")
    created_by_username = serializers.ReadOnlyField(source="created_by.username")
    created_by_full_name = serializers.ReadOnlyField(source="created_by.full_name")
    modified_by_uuid = serializers.ReadOnlyField(source="modified_by.uuid")
    modified_by_username = serializers.ReadOnlyField(source="modified_by.username")
    modified_by_full_name = serializers.ReadOnlyField(source="modified_by.full_name")

    class Meta:
        model = orders_models.CustomerOrderAutoApproval
        fields = (
            "uuid",
            "url",
            "customer",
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
                "view_name": "marketplace-customer-order-auto-approval-detail",
            },
        }

    def validate_monthly_cost_limit(self, value):
        if value <= 0:
            raise serializers.ValidationError(
                _("Monthly cost limit must be greater than zero.")
            )
        return value

    def validate_customer(self, customer):
        # A rule stays with its organization: one sent on update is ignored.
        if self.instance is not None:
            return self.instance.customer
        if orders_models.CustomerOrderAutoApproval.objects.filter(
            customer=customer
        ).exists():
            raise serializers.ValidationError(
                _("An auto-approval rule already exists for this organization.")
            )
        return customer

    def validate(self, attrs):
        customer = self.instance.customer if self.instance else attrs["customer"]
        enabled = attrs.get("enabled", self.instance.enabled if self.instance else True)
        # A blocked or archived organization may still turn its rule off.
        if enabled and (customer.blocked or customer.archived):
            raise serializers.ValidationError(
                {"customer": _("Organization is blocked or archived.")}
            )
        return attrs

    def create(self, validated_data):
        validated_data["created_by"] = self.context["request"].user
        return super().create(validated_data)

    def update(self, instance, validated_data):
        validated_data.pop("customer", None)
        validated_data["modified_by"] = self.context["request"].user
        return super().update(instance, validated_data)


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
            "customer",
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


def confirm_order_request_user_has_offering_consent(
    order: orders_models.Order, request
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
    catalog_models.UserOfferingConsent.objects.get_or_create(
        user=request.user,
        offering=order.offering,
        defaults={"version": version},
    )
