from typing import cast

from django.utils.translation import gettext_lazy as _
from drf_spectacular.drainage import set_override
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_core.core import contributions
from waldur_core.core import serializers as core_serializers
from waldur_core.core.fields import NaturalChoiceField
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.structure import models as structure_models
from waldur_core.structure import serializers as structure_serializers
from waldur_mastermind.marketplace import (
    billing_mode,
    order_callback,
    plugins,
)
from waldur_mastermind.marketplace.catalog import offering_checks
from waldur_mastermind.marketplace.enums import (
    OrdererKinds,
    OrderFlowActors,
    OrderFlowSteps,
    OrderFlowTerminals,
    OrderStates,
    OrderTypes,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_checks, order_flow_description
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders.settings_groups import OrderSettings
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import option_secrets
from waldur_mastermind.marketplace.resources import permissions as resources_permissions

# The smallest price step, used to render prices with a fixed number of places.
from waldur_mastermind.marketplace.resources.item_serializers import BaseItemSerializer
from waldur_mastermind.marketplace.resources.option_secret_serializers import (
    ResourceOptionSecretStatusSerializer,
    serialize_secret_statuses,
)
from waldur_mastermind.marketplace.shared.fields import LimitValueField
from waldur_mastermind.marketplace.shared.spending_limit_serializers import (
    SpendingLimitsField,
)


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
        choices=OrderTypes.choices,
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
        required=False,
        write_only=True,
        help_text=(
            "Records the orderer's consent to the offering's active Terms of "
            "Service. Send true only when the user has seen and accepted "
            "them, never as a default of a client or integration: the order "
            "does not need it, and the consent decides whether the provider "
            "sees the user's account and whether a remote offering pushes "
            "them to the remote project."
        ),
    )

    @extend_schema_field(serializers.ChoiceField(choices=OrderStates.labels))
    def get_state(self, obj) -> str:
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
    """An edit of a pending order; ``orders.services.update_pending_order``
    checks and writes it."""

    class Meta(BaseOrderSerializer.Meta):
        fields = ("limits", "attributes", "start_date")
        protected_fields = ()

    def validate_attributes(self, attributes):
        order = cast(orders_models.Order, self.instance)
        offering_checks.clean_attributes(attributes, order.offering.category)
        return attributes

    def validate(self, attrs):
        # Checked against the order as it was placed; update() writes it.
        self.checked_edit = order_checks.clean_pending_order_edit(
            order=cast(orders_models.Order, self.instance),
            actor=orders_services.OrderActor.from_request(self.context["request"]),
            edit=attrs,
        )
        return attrs

    def update(self, instance, validated_data):
        return orders_services.update_pending_order(
            order=instance,
            actor=orders_services.OrderActor.from_request(self.context["request"]),
            edit=self.checked_edit,
        )


# Provider-supplied attributes on approval; validated and applied under a row
# lock by orders.services.approve_by_provider.
class OrderApproveByProviderSerializer(serializers.Serializer):
    attributes = serializers.JSONField(required=False)


class OrderProviderInfoSerializer(serializers.Serializer):
    provider_message = core_serializers.HTMLCleanField(required=False, allow_blank=True)
    provider_message_url = serializers.URLField(required=False, allow_blank=True)
    # An empty value removes the stored file; leaving it out keeps it.
    provider_message_attachment = serializers.FileField(required=False, allow_null=True)


class OrderConsumerInfoSerializer(serializers.Serializer):
    consumer_message = core_serializers.HTMLCleanField(required=False, allow_blank=True)
    # An empty value removes the stored file; leaving it out keeps it.
    consumer_message_attachment = serializers.FileField(required=False, allow_null=True)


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
        choices=[(value, value) for value in OrderStates.labels], read_only=True
    )
    type = serializers.ChoiceField(
        choices=[(value.lower(), value.lower()) for value in OrderTypes.labels],
        read_only=True,
    )
    created = serializers.DateTimeField(read_only=True)


def _load_order_option_secrets(
    orders, ctx: contributions.RenderContext
) -> dict[int, dict]:
    """Batch-load secret option statuses for every order on the page."""
    pairs = {
        (order.resource_id, order.offering) for order in orders if order.resource_id
    }
    statuses = option_secrets.load_secret_statuses(pairs) if pairs else {}
    return {
        order.pk: serialize_secret_statuses(statuses.get(order.resource_id, {}))
        if order.resource_id
        else {}
        for order in orders
    }


class OrderDetailsSerializer(BaseOrderSerializer):
    # Fields other apps show on an order (proposal's award, marketplace_support's
    # issue) are contributions (waldur_core.core.contributions), which load
    # for a whole page at once.
    batch_fields = (
        contributions.FieldBatch(
            key="option_secrets",
            load=_load_order_option_secrets,
            fields={
                "option_secrets": contributions.Projection(
                    contributions.ValueField(
                        schema=serializers.DictField(
                            child=ResourceOptionSecretStatusSerializer()
                        ),
                        help_text=_(
                            "Of the order's resource: whether each secret option of the "
                            "offering is set, by option name. Never the value."
                        ),
                    ),
                    default={},
                ),
            },
        ),
    )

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
        )
        extra_kwargs = {
            **BaseOrderSerializer.Meta.extra_kwargs,
            "url": {"lookup_field": "uuid", "view_name": "marketplace-order-detail"},
        }

    auto_approved = serializers.SerializerMethodField()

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
        # A release change is an option change that holds only the release.
        if order.is_release_change:
            return "release_change"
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
    type = NaturalChoiceField(choices=OrderTypes.choices, read_only=True)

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

        if not OrderSettings.load().enable_order_start_date:
            fields.pop("start_date", None)
        return fields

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

    def validate(self, attrs):
        """The checks of ``orders.order_checks.clean_new_order``: against the
        project, the offering and the caller, before the resource exists.
        ``create()`` places the order they passed."""
        attrs = super().validate(attrs)
        self.checked_order = order_checks.clean_new_order(
            project=attrs["project"],
            offering=attrs["offering"],
            actor=orders_services.OrderActor.from_request(self.context["request"]),
            plan=attrs.get("plan"),
            attributes=dict(attrs.get("attributes", {})),
            spending_limits=attrs.get("spending_limits"),
            start_date=attrs.get("start_date"),
        )
        if "attributes" in attrs:
            attrs["attributes"] = self.checked_order.attributes
        attrs["spending_limits"] = self.checked_order.spending_limits
        return attrs

    def create(self, validated_data):
        """Place the order ``validate()`` checked, through
        ``orders.services.place_order``."""
        request = self.context["request"]
        return orders_services.place_order(
            project=validated_data["project"],
            offering=validated_data["offering"],
            actor=orders_services.OrderActor.from_request(request),
            plan=validated_data.get("plan"),
            attributes=validated_data.get("attributes", {}),
            limits=validated_data.get("limits", {}),
            spending_limits=validated_data.get("spending_limits"),
            start_date=validated_data.get("start_date"),
            accepting_terms_of_service=validated_data.get(
                "accepting_terms_of_service", False
            ),
            resource_slug=validated_data.get("slug") or "",
            option_secrets=getattr(self, "_option_secrets", None),
            checked=self.checked_order,
        )

    def get_filtered_field_names(self):
        return ("project",)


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
        choices=[
            choice
            for choice in OrdererKinds.choices
            if choice[0] in order_flow_description.ORDERER_KINDS
        ],
        default=OrdererKinds.ANY,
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
        if orderer == OrdererKinds.ROLE:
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
    key = serializers.ChoiceField(choices=OrderFlowSteps.choices)
    # A field named like an attribute of the base class.
    label = serializers.CharField()  # ty: ignore[invalid-assignment]
    actor = serializers.ChoiceField(choices=OrderFlowActors.choices)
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
    key = serializers.ChoiceField(choices=OrderFlowTerminals.choices)
    from_steps = serializers.ListField(child=serializers.CharField())
    retry = serializers.BooleanField(
        help_text="Whether an order ending here can be retried."
    )


class OrderFlowOrderKindSerializer(serializers.Serializer):
    key = serializers.CharField()
    # A field named like an attribute of the base class.
    label = serializers.CharField()  # ty: ignore[invalid-assignment]
    supported = serializers.BooleanField()
    reason = serializers.CharField(allow_blank=True)
    sources = OrderFlowSourceSerializer(many=True)


class OrderFlowOrdererSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=OrdererKinds.choices)
    role = serializers.CharField(allow_null=True)
    # A field named like an attribute of the base class.
    label = serializers.CharField(allow_blank=True)  # ty: ignore[invalid-assignment]


class OrderFlowActorSerializer(serializers.Serializer):
    key = serializers.ChoiceField(choices=OrderFlowActors.choices)
    # A field named like an attribute of the base class.
    label = serializers.CharField()  # ty: ignore[invalid-assignment]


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
