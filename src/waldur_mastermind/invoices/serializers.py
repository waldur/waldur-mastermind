import datetime
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from operator import attrgetter, itemgetter
from typing import TYPE_CHECKING, Any, cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import F, Field, Prefetch, Q, Sum
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import exceptions, serializers
from rest_framework.request import Request

from waldur_core.core import contributions
from waldur_core.core import serializers as core_serializers
from waldur_core.core import utils as core_utils
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.permissions.utils import (
    build_role_index,
    check_pat_binding,
    has_permission,
)
from waldur_core.structure import managers as structure_managers
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure.managers import (
    filter_queryset_for_user,
    get_connected_customers,
)
from waldur_core.structure.settings_groups import OrganizationSettings
from waldur_mastermind.common.mixins import PRICE_DECIMAL_PLACES, PRICE_MAX_DIGITS
from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.invoices.settings_groups import InvoiceSettings
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import BillingTypes
from waldur_mastermind.marketplace.usage import models as usage_models

from . import log, models, utils, vat


class ResourceLimitPeriod(serializers.Serializer):
    start = serializers.CharField(help_text="Start date of the resource limit period")
    end = serializers.CharField(help_text="End date of the resource limit period")
    # A component may allow fractional limits, and this serializer is what the
    # generated clients are typed from for details.resource_limit_periods.
    quantity = serializers.FloatField(
        help_text="Quantity of resources consumed during this period"
    )
    billing_periods = serializers.IntegerField(help_text="Number of billing periods")
    total = serializers.CharField(help_text="Total amount for this period")


class InvoiceItemDetailsSerializer(serializers.Serializer):
    resource_name = serializers.CharField(help_text="Name of the marketplace resource")
    resource_uuid = serializers.UUIDField(help_text="UUID of the marketplace resource")
    plan_name = serializers.CharField(help_text="Name of the pricing plan")
    plan_uuid = serializers.UUIDField(help_text="UUID of the pricing plan")
    offering_type = serializers.CharField(help_text="Type of the offering")
    offering_name = serializers.CharField(help_text="Name of the offering")
    offering_uuid = serializers.UUIDField(help_text="UUID of the offering")
    service_provider_name = serializers.CharField(
        help_text="Name of the service provider"
    )
    service_provider_uuid = serializers.UUIDField(
        help_text="UUID of the service provider"
    )
    plan_component_id = serializers.IntegerField(help_text="ID of the plan component")
    offering_component_type = serializers.CharField(
        help_text="Type of the offering component"
    )
    offering_component_name = serializers.CharField(
        help_text="Name of the offering component"
    )
    resource_limit_periods = ResourceLimitPeriod(
        many=True, help_text="List of resource limit periods for this invoice item"
    )


@extend_schema_field(InvoiceItemDetailsSerializer)
class InvoiceItemDetailsField(serializers.JSONField):
    pass


class InvoiceItemSerializer(serializers.HyperlinkedModelSerializer):
    tax = serializers.DecimalField(max_digits=PRICE_DECIMAL_PLACES, decimal_places=2)
    total = serializers.DecimalField(max_digits=PRICE_MAX_DIGITS, decimal_places=2)
    factor = serializers.IntegerField(read_only=True, source="get_factor")
    measured_unit = serializers.CharField(read_only=True, source="get_measured_unit")
    resource_uuid = serializers.UUIDField(read_only=True, source="resource.uuid")
    resource_name = serializers.CharField(read_only=True, source="resource.name")
    project_uuid = serializers.UUIDField(
        read_only=True, allow_null=True, source="get_project_uuid"
    )
    project_name = serializers.CharField(read_only=True, source="get_project_name")
    details = InvoiceItemDetailsField()
    billing_type = serializers.SerializerMethodField()
    credit = serializers.SerializerMethodField()

    # The API schema leaves out that this is null without a plan component.
    @extend_schema_field(str)
    def get_billing_type(self, item: models.InvoiceItem) -> str | None:
        plan_component = item.get_plan_component()
        if plan_component and plan_component.component:
            return billing_mode.resolve_component(
                plan_component.component, plan_component.plan
            ).billing_type
        return None

    def get_credit(self, item: models.InvoiceItem) -> bool:
        return item.credit is not None

    class Meta:
        model = models.InvoiceItem
        fields = (
            "uuid",
            "url",
            "name",
            "price",
            "tax",
            "total",
            "unit_price",
            "unit",
            "factor",
            "measured_unit",
            "start",
            "end",
            "article_code",
            "project_name",
            "project_uuid",
            "quantity",
            "details",
            "resource",
            "resource_uuid",
            "resource_name",
            "billing_type",
            "backend_uuid",
            "credit",
        )
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "invoice-item-detail"},
            "resource": {
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-detail",
            },
            "backend_uuid": {"read_only": True},
        }


class InvoiceItemDetailSerializer(serializers.HyperlinkedModelSerializer):
    offering_uuid = serializers.UUIDField(
        read_only=True, source="resource.offering.uuid"
    )
    offering_name = serializers.SerializerMethodField()
    offering_component_type = serializers.SerializerMethodField()
    project_uuid = serializers.UUIDField(
        read_only=True, allow_null=True, source="get_project_uuid"
    )
    project_name = serializers.CharField(read_only=True, source="get_project_name")
    customer_uuid = serializers.UUIDField(
        read_only=True, source="invoice.customer.uuid"
    )
    customer_name = serializers.CharField(
        read_only=True, source="invoice.customer.name"
    )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_offering_name(self, obj: models.InvoiceItem) -> str | None:
        if obj.resource and obj.resource.offering:
            return obj.resource.offering.name

        if obj.details and "offering_name" in obj.details:
            return obj.details["offering_name"]

        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_offering_component_type(self, obj: models.InvoiceItem) -> str | None:
        # Use direct relationship first
        if obj.plan_component and obj.plan_component.component:
            return obj.plan_component.component.type

        # Fallback to details field for backward compatibility
        if obj.details and "offering_component_type" in obj.details:
            return obj.details["offering_component_type"]

        return None

    class Meta:
        model = models.InvoiceItem
        fields = (
            "invoice",
            "resource",
            "uuid",
            "article_code",
            "unit_price",
            "unit",
            "quantity",
            "measured_unit",
            "name",
            "start",
            "end",
            "price",
            "details",
            "offering_uuid",
            "offering_name",
            "offering_component_type",
            "project_uuid",
            "project_name",
            "customer_uuid",
            "customer_name",
        )
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "invoice-item-detail"},
            "invoice": {"lookup_field": "uuid", "view_name": "invoice-detail"},
            "resource": {
                "lookup_field": "uuid",
                "view_name": "marketplace-resource-detail",
            },
        }

    def create(self, validated_data):
        resource = validated_data.get("resource")
        if resource:
            validated_data["project"] = resource.project
        return super().create(validated_data)


class InvoiceItemTotalPriceSerializer(serializers.Serializer):
    total_price = serializers.DecimalField(
        max_digits=PRICE_MAX_DIGITS,
        decimal_places=PRICE_DECIMAL_PLACES,
        help_text="Total price for the invoice item",
    )


class InvoiceItemUpdateSerializer(serializers.HyperlinkedModelSerializer):
    class Meta:
        model = models.InvoiceItem
        fields = ("article_code", "quantity", "unit_price", "start", "end")
        extra_kwargs = {"quantity": {"required": False}}

    def get_fields(self):
        fields = super().get_fields()

        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields

        if self.instance:
            plan_component = self.instance.get_plan_component()
            if plan_component and plan_component.component:
                effective = billing_mode.resolve_component(
                    plan_component.component, plan_component.plan
                )
                if effective.billing_type == BillingTypes.FIXED:
                    del fields["quantity"]
                else:
                    del fields["start"]
                    del fields["end"]
        return fields

    def update(self, instance, validated_data):
        """
        Update related ComponentUsage when quantity is being updated.
        """
        invoice_item = instance
        plan_component = invoice_item.get_plan_component()
        if plan_component and plan_component.component:
            offering_component = plan_component.component
            effective = billing_mode.resolve_component(
                offering_component, plan_component.plan
            )
            if effective.billing_type == BillingTypes.USAGE:
                resource = invoice_item.resource
                if not resource:
                    raise ValidationError(
                        _("Marketplace resource is not defined in invoice item.")
                    )
                component_usages = usage_models.ComponentUsage.objects.filter(
                    resource=resource,
                    component=offering_component,
                    billing_period__year=invoice_item.invoice.year,
                    billing_period__month=invoice_item.invoice.month,
                )
                # After a plan switch the month holds one usage row per plan
                # period; edit the row behind this item, not its sibling.
                plan_period_uuid = (invoice_item.details or {}).get("plan_period_uuid")
                if plan_period_uuid:
                    component_usages = component_usages.filter(
                        plan_period__uuid=plan_period_uuid
                    )
                component_usage = component_usages.order_by("date").last()
                if not component_usage:
                    raise ValidationError(_("Component usage is not found."))
                quantity = validated_data.get("quantity")
                component_usage.usage = quantity
                component_usage.save(update_fields=["usage"])
            elif effective.billing_type == BillingTypes.FIXED:
                invoice_item = super().update(invoice_item, validated_data)
                invoice_item._update_quantity()
                return invoice_item

        return super().update(invoice_item, validated_data)


class InvoiceItemCompensationSerializer(serializers.Serializer):
    offering_component_name = serializers.CharField(
        help_text="Name of the offering component for compensation"
    )


class InvoiceItemMigrateToSerializer(serializers.HyperlinkedModelSerializer):
    invoice = serializers.HyperlinkedRelatedField(
        view_name="invoice-detail",
        lookup_field="uuid",
        queryset=models.Invoice.objects.all(),
    )

    class Meta:
        model = models.InvoiceItem
        fields = ("invoice",)


class InvoiceItemUUIDSerializer(serializers.Serializer):
    invoice_item_uuid = serializers.UUIDField()


class CustomerDetailsSerializer(serializers.ModelSerializer):
    country_name = serializers.ReadOnlyField(source="get_country_display")

    class Meta:
        model = structure_models.Customer
        fields = (
            "name",
            "address",
            "country",
            "country_name",
            "email",
            "postal",
            "phone_number",
            "bank_name",
            "bank_account",
            "vat_code",
        )


def _load_item_totals(invoices, ctx: contributions.RenderContext):
    """Sum up the items of every invoice of the page, by what they are."""

    def total(condition: Q) -> Sum:
        return Sum(F("quantity") * F("unit_price"), filter=condition, default=0)

    rows = (
        models.InvoiceItem.objects.filter(
            invoice_id__in=[invoice.pk for invoice in invoices]
        )
        .order_by()
        .values("invoice_id")
        .annotate(
            compensations=total(Q(credit__isnull=False)),
            incurred_costs=total(Q(credit__isnull=True)),
            volume_discounts=total(Q(details__is_discount=True)),
        )
    )
    return {row["invoice_id"]: row for row in rows}


def _item_total(name: str, help_text: str | None = None) -> contributions.Projection:
    return contributions.Projection(
        contributions.ValueField(
            schema={"type": "number", "format": "double"}, help_text=help_text
        ),
        get=itemgetter(name),
        default=Decimal(0),
    )


class InvoiceSerializer(
    core_serializers.RestrictedSerializerMixin,
    contributions.BatchFieldsMixin,
    serializers.HyperlinkedModelSerializer,
):
    batch_fields = (
        contributions.FieldBatch(
            key="item_totals",
            load=_load_item_totals,
            fields={
                "compensations": _item_total("compensations"),
                "incurred_costs": _item_total("incurred_costs"),
                "volume_discounts": _item_total(
                    "volume_discounts",
                    "What the volume discount lines take off, as a negative "
                    "amount like `compensations`. Already part of `price` and "
                    "`incurred_costs`; on an open invoice the lines are "
                    "estimates.",
                ),
            },
        ),
    )
    price = serializers.DecimalField(
        max_digits=PRICE_MAX_DIGITS, decimal_places=PRICE_DECIMAL_PLACES
    )
    tax = serializers.DecimalField(
        max_digits=PRICE_MAX_DIGITS, decimal_places=PRICE_DECIMAL_PLACES
    )
    total = serializers.DecimalField(
        max_digits=PRICE_MAX_DIGITS, decimal_places=PRICE_DECIMAL_PLACES
    )
    items = serializers.SerializerMethodField()
    issuer_details = serializers.SerializerMethodField()
    customer_details = CustomerDetailsSerializer(source="customer")
    due_date = serializers.DateField(read_only=True, allow_null=True)

    class Meta:
        model = models.Invoice
        fields = (
            "url",
            "uuid",
            "number",
            "customer",
            "price",
            "tax",
            "total",
            "state",
            "year",
            "month",
            "issuer_details",
            "invoice_date",
            "due_date",
            "customer",
            "customer_details",
            "items",
            "backend_id",
            "payment_url",
            "reference_number",
            "notification_sent_at",
        )
        read_only_fields = ("notification_sent_at",)
        extra_kwargs = {
            "url": {"lookup_field": "uuid"},
            "customer": {"lookup_field": "uuid"},
        }

    # Fields the model computes from the invoice's items.
    ITEM_TOTALS = {"price", "tax", "total"}

    @staticmethod
    def eager_load(queryset, request=None):
        """Load the items once per page, and only for the fields that read
        them: ``?field=`` may ask for none."""
        queryset = queryset.select_related("customer")
        fields = set(request.query_params.getlist("field")) if request else set()
        items = models.InvoiceItem.objects.order_by("project_name", "name")
        if not fields or "items" in fields:
            return queryset.prefetch_related(
                Prefetch("items", models.with_item_serialization_hints(items))
            )
        if fields & InvoiceSerializer.ITEM_TOTALS:
            return queryset.prefetch_related(Prefetch("items", items))
        return queryset

    @extend_schema_field(CustomerDetailsSerializer)
    def get_issuer_details(self, invoice):
        return settings.WALDUR_INVOICES["ISSUER_DETAILS"]

    @extend_schema_field(InvoiceItemSerializer(many=True))
    def get_items(self, invoice: models.Invoice):
        if "items" in getattr(invoice, "_prefetched_objects_cache", {}):
            # Prefetched by eager_load, in this order.
            qs = invoice.items.all()
        else:
            qs = invoice.items.order_by("project_name", "name")
        items = utils.filter_invoice_items(qs)
        serializer = InvoiceItemSerializer(items, many=True, context=self.context)
        return serializer.data


class InvoiceItemCostsForPeriodSerializer(serializers.Serializer):
    period = serializers.ChoiceField(
        choices=models.PeriodMixin.Periods.choices,
        default=models.PeriodMixin.Periods.TOTAL,
        help_text="Period for which statistics should be calculated.",
    )


class InvoiceItemProjectCostsForPeriodSerializer(InvoiceItemCostsForPeriodSerializer):
    project_uuid = serializers.UUIDField(
        help_text="UUID of the project for which statistics should be calculated."
    )
    resource_uuid = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Optional marketplace resource UUID. When provided, costs are "
        "limited to this resource only.",
    )

    def validate(self, attrs):
        user = self.context["request"].user
        project_uuid = attrs["project_uuid"]
        queryset = structure_models.Project.objects.filter(uuid=project_uuid)
        queryset = filter_queryset_for_user(queryset, user)
        if not queryset.exists():
            raise exceptions.NotFound("Project with UUID %s not found." % project_uuid)
        return attrs


class InvoiceItemCustomerCostsForPeriodSerializer(InvoiceItemCostsForPeriodSerializer):
    customer_uuid = serializers.UUIDField(
        help_text="UUID of the customer for which statistics should be calculated."
    )

    def validate(self, attrs):
        user = self.context["request"].user
        customer_uuid = attrs["customer_uuid"]
        queryset = structure_models.Customer.objects.filter(uuid=customer_uuid)
        queryset = filter_queryset_for_user(queryset, user)
        if not queryset.exists():
            raise exceptions.NotFound(
                "Customer with UUID %s not found." % customer_uuid
            )
        return attrs


class InvoiceItemReportSerializer(serializers.ModelSerializer):
    invoice_number = serializers.ReadOnlyField(source="invoice.number")
    invoice_uuid = serializers.UUIDField(read_only=True, source="invoice.uuid")
    invoice_year = serializers.ReadOnlyField(source="invoice.year")
    invoice_month = serializers.ReadOnlyField(source="invoice.month")
    invoice_date = serializers.ReadOnlyField(source="invoice.invoice_date")
    due_date = serializers.DateField(
        source="invoice.due_date", read_only=True, allow_null=True
    )
    customer_uuid = serializers.UUIDField(
        read_only=True, source="invoice.customer.uuid"
    )
    customer_name = serializers.ReadOnlyField(source="invoice.customer.name")

    class Meta:
        model = models.InvoiceItem
        fields = (
            "customer_uuid",
            "customer_name",
            "project_uuid",
            "project_name",
            "invoice_uuid",
            "invoice_number",
            "invoice_year",
            "invoice_month",
            "invoice_date",
            "due_date",
            "invoice_price",
            "invoice_tax",
            "invoice_total",
            "name",
            "article_code",
            "price",
            "tax",
            "total",
            "unit_price",
            "unit",
            "start",
            "end",
        )
        decimal_fields = (
            "price",
            "tax",
            "total",
            "unit_price",
            "invoice_price",
            "invoice_tax",
            "invoice_total",
        )
        decimal_fields_extra_kwargs = {
            "invoice_price": {
                "source": "invoice.price",
            },
            "invoice_tax": {
                "source": "invoice.tax",
            },
            "invoice_total": {
                "source": "invoice.total",
            },
        }

    def build_field(self, field_name, info, model_class, nested_depth):
        if field_name in self.Meta.decimal_fields:
            field_class = serializers.DecimalField
            field_kwargs: dict[str, Any] = dict(
                max_digits=20,
                decimal_places=2,
                coerce_to_string=True,
            )
            default_kwargs = self.Meta.decimal_fields_extra_kwargs.get(field_name)
            if default_kwargs:
                field_kwargs.update(default_kwargs)
            return field_class, field_kwargs

        return super().build_field(field_name, info, model_class, nested_depth)

    def get_extra_kwargs(self):
        extra_kwargs = super().get_extra_kwargs()
        extra_kwargs.update(
            settings.WALDUR_INVOICES["INVOICE_REPORTING"]["SERIALIZER_EXTRA_KWARGS"]
        )
        return extra_kwargs


def has_single_plan(invoice_item) -> bool:
    return bool(
        invoice_item.resource and invoice_item.resource.offering.plans.count() == 1
    )


def name_with_plan(invoice_item) -> str:
    """The item name with the plan appended, unless the name already has it."""
    plan_name = invoice_item.details.get("plan_name")
    # Generated item names read "<resource> (<offering> / <plan>)...", see
    # marketplace.billing_utils.get_invoice_item_name.
    if not plan_name or f" / {plan_name})" in invoice_item.name:
        return invoice_item.name
    return f"{invoice_item.name} / {plan_name}"


def single_plan_component_text(invoice_item) -> str:
    """
    "<resource> (<offering>) / <component>" for an item of a single-plan
    offering. Resource and offering names come from the snapshot taken when the
    item was created, so re-exporting a past month gives the same text after
    either is renamed; the live names are only used for items without one.
    """
    details = invoice_item.details
    resource = invoice_item.resource
    resource_name = details.get("resource_name") or resource.name
    offering_name = details.get("offering_name") or resource.offering.name
    text = f"{resource_name} ({offering_name}) / {details['offering_component_name']}"
    if invoice_item.name.endswith(" (Overage)"):
        text += " (Overage)"
    return text


core_serializers.register_meta_option("decimal_fields", InvoiceItemReportSerializer)
core_serializers.register_meta_option(
    "decimal_fields_extra_kwargs", InvoiceItemReportSerializer
)


class SAPReportSerializer(serializers.Serializer):
    registrikood = serializers.ReadOnlyField(
        source="invoice.customer.registration_code"
    )
    country = serializers.ReadOnlyField(source="invoice.customer.country")
    doc_type = serializers.SerializerMethodField(method_name="get_doc_type_field")
    purch_no_c = serializers.SerializerMethodField(method_name="get_purch_no_c")
    bill_date = serializers.SerializerMethodField(method_name="get_last_day_of_month")
    material = serializers.SerializerMethodField(method_name="get_material_code")
    req_qty = serializers.SerializerMethodField(method_name="get_quantity")
    sales_unit = serializers.SerializerMethodField(method_name="get_sales_unit")
    cond_value = serializers.SerializerMethodField(method_name="get_cond_value")
    sales_org = serializers.SerializerMethodField(method_name="get_sales_org_field")
    sales_off = serializers.SerializerMethodField(method_name="get_empty_field")
    eeluks = serializers.SerializerMethodField(method_name="get_eeluks_field")
    fund = serializers.SerializerMethodField(method_name="get_fund_field")
    funka = serializers.SerializerMethodField(method_name="get_funka_field")
    makset = serializers.SerializerMethodField(method_name="get_makset_field")
    maksjareg = serializers.SerializerMethodField(method_name="get_maksjareg_field")
    tekst_1 = serializers.SerializerMethodField(method_name="get_vali_field")
    projektielement = serializers.SerializerMethodField(method_name="get_empty_field")
    ressurss_kulukont = serializers.SerializerMethodField(
        method_name="get_ressurss_kulukont_field"
    )
    tekst_2 = serializers.SerializerMethodField(method_name="get_tekst_2_field")
    maarang = serializers.ReadOnlyField(source="get_empty_field")
    km_kood = serializers.SerializerMethodField(method_name="get_vat")
    kuluuksus = serializers.SerializerMethodField(method_name="get_kuluuksus_field")
    saaja_info = serializers.SerializerMethodField(method_name="get_saaja_info")
    divisjon = serializers.SerializerMethodField(method_name="get_empty_field")
    toetus = serializers.SerializerMethodField(method_name="get_empty_field")
    partii = serializers.SerializerMethodField(method_name="get_empty_field")
    ladu = serializers.SerializerMethodField(method_name="get_empty_field")
    grupitunnus = serializers.ReadOnlyField(source="get_project_name")

    class Meta:
        fields = (
            "registrikood",
            "country",
            "doc_type",
            "purch_no_c",
            "bill_date",
            "material",
            "req_qty",
            "sales_unit",
            "cond_value",
            "sales_org",
            "sales_off",
            "eeluks",
            "fund",
            "funka",
            "makset",
            "maksjareg",
            "tekst_1",
            "projektielement",
            "ressurss_kulukont",
            "tekst_2",
            "maarang",
            "km_kood",
            "kuluuksus",
            "saaja_info",
            "divisjon",
            "toetus",
            "partii",
            "ladu",
            "grupitunnus",
        )

    def format_date(self, date):
        if date:
            return date.strftime("%d.%m.%Y")
        return ""

    def get_quantity(self, invoice_item):
        return quantize_price(invoice_item.quantity)

    def get_doc_type_field(self, invoice_item):
        return "ZETA"

    def get_sales_org_field(self, invoice_item):
        return settings.WALDUR_INVOICES["INVOICE_REPORTING"]["SAP_PARAMS"]["ORG_CODE"]

    def get_kuluuksus_field(self, invoice_item):
        return settings.WALDUR_INVOICES["INVOICE_REPORTING"]["SAP_PARAMS"]["KULUUKSUS"]

    def get_sales_unit(self, invoice_item):
        try:
            return invoice_item.article_code.split("_")[2]
        except IndexError:
            return (
                "Article code is in unexpected format. Cannot extract sales unit! %s"
                % invoice_item.article_code
            )

    def get_cond_value(self, invoice_item):
        return f"{invoice_item.unit_price:.4f}".replace(".", ",")

    def get_material_code(self, invoice_item):
        try:
            return invoice_item.article_code.split("_")[0]
        except IndexError:
            return (
                "Article code is in unexpected format. Cannot extract material code! %s"
                % invoice_item.article_code
            )

    def get_invoice_date(self, invoice_item):
        date = invoice_item.invoice.invoice_date
        return self.format_date(date)

    def get_purch_no_c(self, invoice_item: models.InvoiceItem):
        customer = invoice_item.invoice.customer
        return customer.agreement_number

    def get_empty_field(self, invoice_item):
        return ""

    def get_fund_field(self, invoice_item):
        return settings.WALDUR_INVOICES["INVOICE_REPORTING"]["SAP_PARAMS"]["FUND"]

    def get_eeluks_field(self, invoice_item):
        return settings.WALDUR_INVOICES["INVOICE_REPORTING"]["SAP_PARAMS"]["EELUKS"]

    def get_funka_field(self, invoice_item):
        return settings.WALDUR_INVOICES["INVOICE_REPORTING"]["SAP_PARAMS"]["FUNKA"]

    def get_makset_field(self, invoice_item):
        return settings.WALDUR_INVOICES["INVOICE_REPORTING"]["SAP_PARAMS"]["MAKSET"]

    def get_maksjareg_field(self, invoice_item):
        customer = invoice_item.invoice.customer
        if customer.sponsor_number:
            return customer.sponsor_number
        else:
            return ""

    def get_vali_field(self, invoice_item):
        return f"Record no {invoice_item.invoice.number}. Periood: {invoice_item.invoice.month}/{invoice_item.invoice.year}"

    def get_tekst_2_field(self, invoice_item):
        # If a single plan for an offering exists, skip it from display
        if has_single_plan(invoice_item):
            if "offering_component_name" in invoice_item.details:
                return single_plan_component_text(invoice_item)
            return invoice_item.name
        return name_with_plan(invoice_item)

    def get_vat(self, invoice_item):
        return settings.WALDUR_INVOICES["INVOICE_REPORTING"]["SAP_PARAMS"]["KM_KOOD"]

    def get_ressurss_kulukont_field(self, invoice_item):
        try:
            return invoice_item.article_code.split("_")[1]
        except IndexError:
            return (
                "Article code is in unexpected format. Cannot extract kulukont! %s"
                % invoice_item.article_code
            )

    def get_saaja_info(self, invoice_item):
        return invoice_item.invoice.customer.contact_details

    def get_measured_unit(self, invoice_item):
        return invoice_item.measured_unit

    def get_first_day(self, invoice_item):
        year = invoice_item.invoice.year
        month = invoice_item.invoice.month
        return datetime.date(year=year, month=month, day=1)

    def get_last_day_of_month(self, invoice_item):
        first_day = self.get_first_day(invoice_item)
        last_day = core_utils.month_end(first_day)
        return self.format_date(last_day)


# SAF is accounting soft from Estonia: www.sysdec.ee/safsaf.htm
class SAFReportSerializer(serializers.Serializer):
    DOKNR = serializers.ReadOnlyField(source="invoice.number")
    KUUPAEV = serializers.SerializerMethodField(method_name="get_last_day_of_month")
    VORMKUUP = serializers.SerializerMethodField(method_name="get_invoice_date")
    MAKSEAEG = serializers.SerializerMethodField(method_name="get_due_date")
    YKSUS = serializers.ReadOnlyField(source="invoice.customer.agreement_number")
    PARTNER = serializers.SerializerMethodField(method_name="get_partner")
    ARTIKKEL = serializers.ReadOnlyField(source="article_code")
    KOGUS = serializers.IntegerField(source="quantity")
    SUMMA = serializers.SerializerMethodField(method_name="get_total")
    RMAKSUSUM = serializers.SerializerMethodField(method_name="get_tax")
    RMAKSULIPP = serializers.SerializerMethodField(method_name="get_vat")
    ARTPROJEKT = serializers.SerializerMethodField(method_name="get_project")
    ARTNIMI = serializers.SerializerMethodField(method_name="get_artnimi_field")
    VALI = serializers.SerializerMethodField(method_name="get_vali_field")
    U_KONEDEARV = serializers.SerializerMethodField(method_name="get_empty_field")
    U_GRUPPITUNNUS = serializers.ReadOnlyField(source="get_project_name")
    H_PERIOOD = serializers.SerializerMethodField(method_name="get_covered_period")

    class Meta:
        fields = (
            "DOKNR",
            "KUUPAEV",
            "VORMKUUP",
            "MAKSEAEG",
            "YKSUS",
            "PARTNER",
            "ARTIKKEL",
            "KOGUS",
            "SUMMA",
            "RMAKSUSUM",
            "RMAKSULIPP",
            "ARTPROJEKT",
            "ARTNIMI",
            "VALI",
            "U_KONEDEARV",
            "U_GRUPPITUNNUS",
            "H_PERIOOD",
        )

    def format_date(self, date):
        if date:
            return date.strftime("%d.%m.%Y")
        return ""

    def get_partner(self, invoice_item: models.InvoiceItem):
        customer = invoice_item.invoice.customer
        if customer.sponsor_number:
            return customer.sponsor_number
        else:
            return customer.agreement_number

    def get_first_day(self, invoice_item: models.InvoiceItem):
        year = invoice_item.invoice.year
        month = invoice_item.invoice.month
        return datetime.date(year=year, month=month, day=1)

    def get_last_day_of_month(self, invoice_item: models.InvoiceItem) -> str:
        first_day = self.get_first_day(invoice_item)
        last_day = core_utils.month_end(first_day)
        return self.format_date(last_day)

    def get_invoice_date(self, invoice_item: models.InvoiceItem) -> str:
        date = invoice_item.invoice.invoice_date
        return self.format_date(date)

    def get_due_date(self, invoice_item: models.InvoiceItem) -> str:
        date = invoice_item.invoice.due_date
        return self.format_date(date)

    def get_total(self, invoice_item: models.InvoiceItem) -> Decimal:
        return quantize_price(invoice_item.price)

    def get_tax(self, invoice_item: models.InvoiceItem) -> Decimal:
        # SAF expects a specific handling of rounding for VAT
        return invoice_item.tax.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def get_project(self, invoice_item: models.InvoiceItem) -> str:
        return settings.WALDUR_INVOICES["INVOICE_REPORTING"]["SAF_PARAMS"]["ARTPROJEKT"]

    def get_vat(self, invoice_item: models.InvoiceItem) -> str:
        params = settings.WALDUR_INVOICES["INVOICE_REPORTING"]["SAF_PARAMS"]
        if params.get("RMAKSULIPP"):
            return params["RMAKSULIPP"]
        return f"{utils.format_percent(invoice_item.invoice.tax_percent)}%"

    def get_vali_field(self, invoice_item: models.InvoiceItem) -> str:
        if invoice_item.invoice.customer.contact_details:
            return f"Record no {invoice_item.invoice.number}. {invoice_item.invoice.customer.contact_details}"
        else:
            return f"Record no {invoice_item.invoice.number}"

    def get_empty_field(self, invoice_item: models.InvoiceItem):
        return ""

    def get_artnimi_field(self, invoice_item: models.InvoiceItem) -> str:
        if has_single_plan(invoice_item):
            return invoice_item.name
        return name_with_plan(invoice_item)

    def get_covered_period(self, invoice_item: models.InvoiceItem) -> str:
        first_day = self.get_first_day(invoice_item)
        last_day = core_utils.month_end(first_day)
        return f"{self.format_date(first_day)}-{self.format_date(last_day)}"


class PaymentProfileAttributesSerializer(serializers.Serializer):
    end_date = serializers.CharField(required=False)
    agreement_number = serializers.CharField(required=False)
    # Declared IntegerField previously, but every contract_sum value in
    # production is actually a string (e.g. "111") -- this is a documentation-
    # only field (see PaymentProfileAttributesField below), so make it match
    # what's really stored instead of a type that's never actually observed.
    contract_sum = serializers.CharField(required=False)


@extend_schema_field(PaymentProfileAttributesSerializer)
class PaymentProfileAttributesField(serializers.JSONField):
    pass


class PaymentProfileSerializer(serializers.HyperlinkedModelSerializer):
    organization_uuid = serializers.UUIDField(
        read_only=True, source="organization.uuid"
    )
    payment_type_display = serializers.CharField(
        read_only=True, source="get_payment_type_display"
    )
    attributes = PaymentProfileAttributesField(required=False)

    class Meta:
        model = models.PaymentProfile
        fields = (
            "uuid",
            "url",
            "name",
            "organization_uuid",
            "organization",
            "attributes",
            "payment_type",
            "payment_type_display",
            "is_active",
        )
        extra_kwargs = {
            "url": {
                "view_name": "payment-profile-detail",
                "lookup_field": "uuid",
            },
            "organization": {
                "view_name": "customer-detail",
                "lookup_field": "uuid",
            },
        }


class PaymentSerializer(
    serializers.HyperlinkedModelSerializer,
):
    profile = serializers.HyperlinkedRelatedField(
        view_name="payment-profile-detail",
        lookup_field="uuid",
        queryset=models.PaymentProfile.objects.filter(is_active=True),
    )
    invoice = serializers.HyperlinkedRelatedField(
        view_name="invoice-detail",
        lookup_field="uuid",
        read_only=True,
    )
    invoice_uuid = serializers.UUIDField(read_only=True, source="invoice.uuid")
    invoice_period = serializers.SerializerMethodField(method_name="get_invoice_period")
    customer_uuid = serializers.UUIDField(
        read_only=True, source="profile.organization.uuid"
    )

    def get_invoice_period(self, payment: models.Payment) -> str | None:
        if payment.invoice:
            return "%02d-%s" % (payment.invoice.month, payment.invoice.year)

    class Meta:
        model = models.Payment
        fields = (
            "uuid",
            "url",
            "profile",
            "date_of_payment",
            "sum",
            "proof",
            "invoice",
            "invoice_uuid",
            "invoice_period",
            "customer_uuid",
        )
        extra_kwargs = {
            "url": {"view_name": "payment-detail", "lookup_field": "uuid"},
        }


class PaidSerializer(serializers.Serializer):
    date = serializers.DateField(required=True)
    proof = serializers.FileField(required=False)


class LinkToInvoiceSerializer(serializers.Serializer):
    invoice = serializers.HyperlinkedRelatedField(
        view_name="invoice-detail",
        lookup_field="uuid",
        queryset=models.Invoice.objects.filter(state=models.Invoice.States.PAID),
    )


class BackendIdSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Invoice
        fields = ("backend_id",)


class PaymentURLSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Invoice
        fields = ("payment_url",)


class ReferenceNumberSerializer(serializers.ModelSerializer):
    class Meta:
        model = models.Invoice
        fields = ("reference_number",)


class _PaymentProfileAccess:
    """Which organizations the caller is shown the active payment profiles of.

    Owners are, and so is anyone who may list the organization's invoices: the
    invoice pages read the profile to decide whether prices are shown at all,
    so an invoice viewer left without it would see what the owner does not.

    Built once per page by ``load_payment_profiles``, so that a page of
    organizations costs two role queries in all rather than two per row.
    """

    def __init__(self, request, customers):
        self.request = request
        # CUSTOMER.OWNER carries INVOICE.LIST by default, so the permission
        # check alone covers it. The owner check still matters when a
        # deployment's custom-roles.yaml redefines Owner without INVOICE.LIST:
        # owners have always been shown the profiles, and must keep them.
        self.owner_ids = set(get_connected_customers(request.user, CustomerRole.OWNER))
        self.role_index = build_role_index(
            request.user,
            [(PermissionEnum.LIST_INVOICES, customer) for customer in customers],
        )

    def allows(self, customer: structure_models.Customer) -> bool:
        return customer.id in self.owner_ids or has_permission(
            self.request, PermissionEnum.LIST_INVOICES, customer, self.role_index
        )


def load_payment_profiles(customers, ctx):
    """The payment profiles of each organization the caller is shown them of:
    every profile to staff and support, the active ones to whom
    ``_PaymentProfileAccess`` allows. The others are left out, so they show
    ``None``."""
    request = ctx.request
    if request is None:
        return {}
    user = request.user
    if user.is_staff or user.is_support:
        shown = {customer.pk: [] for customer in customers}
        profiles = models.PaymentProfile.objects.filter(organization_id__in=shown)
    else:
        access = _PaymentProfileAccess(request, customers)
        shown = {customer.pk: [] for customer in customers if access.allows(customer)}
        profiles = models.PaymentProfile.objects.filter(
            organization_id__in=shown, is_active=True
        )
    for profile in profiles.select_related("organization"):
        shown[profile.organization.pk].append(profile)
    return shown


# An organization's payment profiles, shown on the organization to whom may
# see them.
CUSTOMER_PAYMENT_PROFILES = contributions.Contribution(
    key="invoices.payment_profiles",
    load=load_payment_profiles,
    fields={
        "payment_profiles": contributions.Projection(
            PaymentProfileSerializer(many=True, read_only=True, allow_null=True)
        )
    },
)


class FinancialReportEmailSerializer(serializers.Serializer):
    emails = serializers.ListField(child=serializers.EmailField())
    year = serializers.IntegerField()
    month = serializers.IntegerField()

    def validate_emails(self, value):
        if len(value) < 1:
            raise serializers.ValidationError("Provide at least one email address")
        return value


class NestedProviderOfferingSerializer(serializers.ModelSerializer):
    class Meta:
        model = catalog_models.Offering
        fields = ("uuid", "url", "type", "name")
        extra_kwargs = {
            "url": {
                "view_name": "marketplace-provider-offering-detail",
                "lookup_field": "uuid",
            },
        }


class NestedPublicOfferingSerializer(serializers.ModelSerializer):
    class Meta:
        model = catalog_models.Offering
        fields = ("uuid", "url", "type", "name")
        extra_kwargs = {
            "url": {
                "view_name": "marketplace-public-offering-detail",
                "lookup_field": "uuid",
            },
        }


class CustomerCreditSerializer(
    core_serializers.ProtectedFieldsMixin, serializers.HyperlinkedModelSerializer
):
    offerings = NestedProviderOfferingSerializer(
        read_only=True,
        many=True,
    )
    customer_name = serializers.ReadOnlyField(source="customer.name")
    customer_uuid = serializers.UUIDField(read_only=True, source="customer.uuid")
    customer_slug = serializers.ReadOnlyField(source="customer.slug")

    class Meta:
        model = models.CustomerCredit
        fields = (
            "uuid",
            "url",
            "value",
            "customer",
            "customer_name",
            "customer_uuid",
            "customer_slug",
            "offerings",
            "end_date",
            "expected_consumption",
            "minimal_consumption",
            "minimal_consumption_logic",
            "grace_coefficient",
            "apply_as_minimal_consumption",
            "allocated_to_projects",
            "consumption_last_month",
            "withdrawable_balance",
            "paid_balance",
            "granted_balance",
        )
        protected_fields = ("customer",)
        read_only_fields = (
            "withdrawable_balance",
            "paid_balance",
            "granted_balance",
        )

        extra_kwargs = {
            "url": {
                "view_name": "customer-credit-detail",
                "lookup_field": "uuid",
            },
            "customer": {
                "view_name": "customer-detail",
                "lookup_field": "uuid",
            },
        }


class CreateCustomerCreditSerializer(CustomerCreditSerializer):
    def validate_end_date(self, end_date):
        if not end_date:
            return

        if end_date and end_date < datetime.date.today():
            raise exceptions.ValidationError(
                _("The end date must be greater than today's date.")
            )

        if end_date.day != 1:
            raise exceptions.ValidationError(
                _("End date must be the first day of the month.")
            )

        return end_date

    def validate_value(self, value):
        # An edit is an untyped write, which opens or draws granted credit.
        # Lowering paid or earned credit has its own typed actions, so that
        # the ledger says what left: a negative top-up, adjust_withdrawable.
        if self.instance and value < self.instance.value:
            if self.instance.value - value > self.instance.granted_balance:
                raise exceptions.ValidationError(
                    _(
                        "The value can only be lowered by the granted credit "
                        "balance. Reverse a top-up or adjust the withdrawable "
                        "balance to lower paid or earned credit."
                    )
                )
        return value

    def get_from_attrs_or_instance(self, attrs, field_name, default=None):
        return attrs.get(field_name, getattr(self.instance, field_name, default))

    def validate(self, attrs):
        expected_consumption = self.get_from_attrs_or_instance(
            attrs, "expected_consumption"
        )
        minimal_consumption_logic = self.get_from_attrs_or_instance(
            attrs, "minimal_consumption_logic"
        )
        end_date = self.get_from_attrs_or_instance(attrs, "end_date")
        value = self.get_from_attrs_or_instance(attrs, "value")

        if expected_consumption and expected_consumption >= value:
            raise exceptions.ValidationError(
                _("Expected consumption must be smaller than the credit.")
            )

        if (
            minimal_consumption_logic
            == models.CustomerCredit.MinimalConsumptionLogic.LINEAR
        ):
            if not end_date:
                raise exceptions.ValidationError(
                    _("End date is required if minimal consumption logic is linear.")
                )
            elif (
                end_date.year == datetime.date.today().year
                and end_date.month == datetime.date.today().month
            ):
                raise exceptions.ValidationError(
                    _(
                        "End date must be greater if minimal consumption logic is linear."
                    )
                )
        return attrs

    # Declared here rather than left to the model, because the field is
    # redeclared on this serializer and model-level help_text does not reach the
    # schema through an explicit field.
    offerings = serializers.HyperlinkedRelatedField(
        view_name="marketplace-provider-offering-detail",
        lookup_field="uuid",
        queryset=catalog_models.Offering.objects.all(),
        required=False,
        allow_null=True,
        many=True,
        help_text=(
            "Offerings the credit may be drawn against. Leave empty to allow all offerings: an empty list means unrestricted, not none. Cost on any other offering is invoiced normally and is never compensated from this credit."
        ),
    )

    def update(self, instance, validated_data):
        old_offerings = set(instance.offerings.all())
        new_offerings = set(validated_data.get("offerings", []))
        instance = super().update(instance, validated_data)

        if old_offerings != new_offerings:
            log.log_changing_of_offerings(
                instance.customer,
                old_offerings,
                new_offerings,
            )

        return instance


class ProjectCreditSerializer(serializers.HyperlinkedModelSerializer):
    if TYPE_CHECKING:
        context: dict[str, Any]

    project_name = serializers.ReadOnlyField(source="project.name")
    project_uuid = serializers.UUIDField(read_only=True, source="project.uuid")
    project_slug = serializers.ReadOnlyField(source="project.slug")
    customer_name = serializers.ReadOnlyField(source="project.customer.name")
    customer_uuid = serializers.UUIDField(
        read_only=True, source="project.customer.uuid"
    )
    customer_slug = serializers.ReadOnlyField(source="project.customer.slug")
    customer_credit = serializers.ReadOnlyField(
        source="project.customer.customercredit.value"
    )
    allocated_customer_credit = serializers.SerializerMethodField(
        method_name="get_allocated_customer_credit"
    )
    offerings = NestedPublicOfferingSerializer(
        read_only=True, many=True, source="project.customer.customercredit.offerings"
    )

    # Derived from the organization credit without disclosing it: how much of
    # this allocation can actually be drawn, and whether the organization
    # balance is the binding constraint.
    # DecimalField, not ReadOnlyField: DRF renders Decimals as strings, but a
    # bare ReadOnlyField gives drf-spectacular nothing to go on, so the schema
    # advertised `number` and the generated SDK typed it as such while the API
    # returned "0.00000". Mirrors the precision of the underlying `value`.
    spendable_value = serializers.DecimalField(
        max_digits=16, decimal_places=5, read_only=True
    )
    # Declared for the same reason as spendable_value: a bare ReadOnlyField
    # leaves drf-spectacular nothing to infer from, and the generated SDK then
    # types as a number what the API renders as a string.
    creditable_cost_this_month = serializers.DecimalField(
        max_digits=16, decimal_places=5, read_only=True, allow_null=True
    )
    is_limited_by_organization_credit = serializers.ReadOnlyField()

    # Organization-wide figures. ProjectCredit is readable by project roles so
    # the dashboard can explain a paused resource, but these three describe the
    # whole organization, so they stay with owners and with roles that may view
    # the organization's accounting (CUSTOMER.VIEW_ACCOUNTING).
    ORGANIZATION_SCOPED_FIELDS = (
        "customer_credit",
        "allocated_customer_credit",
        "offerings",
    )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_allocated_customer_credit(self, project_credit) -> Decimal | None:
        return models.ProjectCredit.objects.filter(
            project__customer=project_credit.project.customer
        ).aggregate(sum=Sum("value"))["sum"]

    def to_representation(self, instance):
        data = super().to_representation(instance)

        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or user.is_staff or user.is_support:
            return data

        customer = instance.project.customer
        # Memoised per response: a list response would otherwise re-run the
        # role lookup for every row. A token's bindings apply to the owner role
        # too: one bound to a project does not reach its organization's money.
        has_owner_access = contributions.RenderContext(self.context).memo(
            ("invoices.owner_access", customer.id),
            lambda: (
                (
                    structure_permissions._has_owner_access(user, customer)
                    and check_pat_binding(request, customer)
                )
                or has_permission(
                    # The user above was read from it.
                    cast(Request, request),
                    PermissionEnum.VIEW_CUSTOMER_ACCOUNTING,
                    customer,
                )
            ),
        )
        if has_owner_access:
            return data

        for field in self.ORGANIZATION_SCOPED_FIELDS:
            data.pop(field, None)
        return data

    def validate_project(self, project):
        # Who may create an allocation for the project is who may update one:
        # staff, or an owner of its organization, within the token's limits.
        structure_permissions.is_owner(self.context["request"], None, obj=project)
        return project

    def validate(self, attrs):
        attrs = super().validate(attrs)
        # Owners edit the rest of their allocations, but paying earlier
        # invoices from one changes what the organization was billed, so only
        # staff may set it. Compared with the stored value rather than refused
        # outright, so that a form sending every field back unchanged passes.
        if self.context["request"].user.is_staff:
            return attrs
        changed = {
            field: _("Only staff can change this setting.")
            for field in models.ProjectCredit.EARLIER_INVOICES_FIELDS
            if field in attrs
            and attrs[field]
            != (
                getattr(self.instance, field)
                if self.instance
                else cast(
                    Field, models.ProjectCredit._meta.get_field(field)
                ).get_default()
            )
        }
        if changed:
            raise serializers.ValidationError(changed)
        # Moving the allocation would set it on another project.
        if (
            self.instance
            and self.instance.pay_earlier_invoices
            and attrs.get("project", self.instance.project) != self.instance.project
        ):
            raise serializers.ValidationError(
                {
                    "project": _(
                        "Only staff can move an allocation that pays earlier invoices."
                    )
                }
            )
        return attrs

    class Meta:
        model = models.ProjectCredit
        fields = (
            "uuid",
            "url",
            "value",
            "project",
            "project_name",
            "project_uuid",
            "project_slug",
            "customer_name",
            "customer_slug",
            "customer_uuid",
            "customer_credit",
            "allocated_customer_credit",
            "consumption_last_month",
            "creditable_cost_this_month",
            "spendable_value",
            "is_limited_by_organization_credit",
            "offerings",
            "end_date",
            "expected_consumption",
            "minimal_consumption",
            "minimal_consumption_logic",
            "grace_coefficient",
            "apply_as_minimal_consumption",
            "mark_unused_credit_as_spent_on_project_termination",
            "pay_earlier_invoices",
            "earlier_invoices_from",
            "earlier_invoices_until",
            "earlier_invoices_compensate_in",
        )

        extra_kwargs = {
            "url": {
                "view_name": "project-credit-detail",
                "lookup_field": "uuid",
            },
            "project": {
                "view_name": "project-detail",
                "lookup_field": "uuid",
            },
        }


class ProjectCreditEarlierInvoicesQuerySerializer(serializers.Serializer):
    earlier_invoices_from = serializers.DateField(
        required=False,
        help_text="First month the credit pays, as its first day, to preview other bounds. Defaults to the credit's own.",
    )
    earlier_invoices_until = serializers.DateField(
        required=False,
        help_text="Last month the credit pays, as its first day, to preview other bounds. Defaults to the credit's own.",
    )


class EarlierInvoiceMonthSerializer(serializers.Serializer):
    period = serializers.DateField(
        format="%Y-%m-%d", help_text="The month, as its first day."
    )
    cost = serializers.DecimalField(
        max_digits=16,
        decimal_places=2,
        help_text="Cost the credit could pay: the project's items on offerings the credit covers, net of volume discounts, before tax.",
    )
    covered = serializers.DecimalField(
        max_digits=16,
        decimal_places=2,
        help_text="What paid for it: the credit compensation on the month's invoice, later payments of the month, and staff refunds of its items.",
    )
    uncovered = serializers.DecimalField(
        max_digits=16,
        decimal_places=2,
        help_text="Cost that nothing paid for yet.",
    )
    in_period = serializers.BooleanField(
        help_text="Whether the month is within the months the credit pays.",
    )


class ProjectCreditEarlierInvoicesSerializer(serializers.Serializer):
    months = EarlierInvoiceMonthSerializer(many=True)
    uncovered = serializers.DecimalField(
        max_digits=16,
        decimal_places=2,
        help_text="Uncovered cost of every month listed: what a period-Total cost policy that takes credit into account counts of them.",
    )
    uncovered_in_period = serializers.DecimalField(
        max_digits=16,
        decimal_places=2,
        help_text="Uncovered cost of the months the credit pays.",
    )
    payable_now = serializers.DecimalField(
        max_digits=16,
        decimal_places=2,
        help_text="What the allocation would pay now: the uncovered cost of the months it pays, capped by what is left of the allocation and of the organization credit after this month's usage so far.",
    )


class PayEarlierInvoicesRequestSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField(
        default=False,
        help_text="Return what would be written without writing anything.",
    )
    compensate_in = serializers.ChoiceField(
        choices=models.ProjectCredit.CompensateIn.choices,
        required=False,
        help_text="Which invoice the compensations go on. Defaults to the credit's earlier_invoices_compensate_in; a payment that is not a dry run also stores it there.",
    )
    earlier_invoices_from = serializers.DateField(
        required=False,
        allow_null=True,
        help_text="First month to pay, as its first day. Defaults to the credit's own; a payment that is not a dry run also stores it.",
    )
    earlier_invoices_until = serializers.DateField(
        required=False,
        allow_null=True,
        help_text="Last month to pay, as its first day. Defaults to the credit's own; a payment that is not a dry run also stores it.",
    )


class EarlierInvoicePaymentSerializer(serializers.Serializer):
    period = serializers.DateField(
        format="%Y-%m-%d", help_text="The month the compensation pays."
    )
    invoice_period = serializers.DateField(
        format="%Y-%m-%d",
        help_text="The month of the invoice the compensation is written on.",
    )
    invoice_uuid = serializers.UUIDField(
        allow_null=True,
        help_text="That invoice; null in a dry run while the current month has no invoice yet.",
    )
    resource_name = serializers.CharField(allow_null=True)
    resource_uuid = serializers.UUIDField(allow_null=True)
    item_name = serializers.CharField(help_text="The cost item the compensation pays.")
    amount = serializers.DecimalField(max_digits=16, decimal_places=2)


class PayEarlierInvoicesSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField()
    compensate_in = serializers.ChoiceField(
        choices=models.ProjectCredit.CompensateIn.choices
    )
    payments = EarlierInvoicePaymentSerializer(many=True)
    total = serializers.DecimalField(max_digits=16, decimal_places=2)
    project_credit_before = serializers.DecimalField(max_digits=16, decimal_places=2)
    project_credit_after = serializers.DecimalField(max_digits=16, decimal_places=2)
    customer_credit_before = serializers.DecimalField(max_digits=16, decimal_places=2)
    customer_credit_after = serializers.DecimalField(max_digits=16, decimal_places=2)


class CustomerAffiliateSerializer(
    core_serializers.ProtectedFieldsMixin, serializers.HyperlinkedModelSerializer
):
    customer_name = serializers.ReadOnlyField(source="customer.name")
    customer_uuid = serializers.UUIDField(read_only=True, source="customer.uuid")
    affiliate_name = serializers.ReadOnlyField(source="affiliate.name")
    affiliate_uuid = serializers.UUIDField(read_only=True, source="affiliate.uuid")
    total_earned = serializers.SerializerMethodField()

    def get_total_earned(self, link) -> float:
        # Prefer the queryset annotation (list endpoint) and fall back to a
        # per-object aggregate when it is absent (e.g. just-created links).
        total = getattr(link, "total_earned_agg", None)
        if total is None:
            total = link.accruals.aggregate(sum=Sum("amount"))["sum"]
        return total or 0

    class Meta:
        model = models.CustomerAffiliate
        fields = (
            "uuid",
            "url",
            "customer",
            "customer_name",
            "customer_uuid",
            "affiliate",
            "affiliate_name",
            "affiliate_uuid",
            "fee_percent",
            "is_active",
            "start_date",
            "end_date",
            "total_earned",
            "created",
        )
        protected_fields = ("customer", "affiliate")

        extra_kwargs = {
            "url": {
                "view_name": "customer-affiliate-detail",
                "lookup_field": "uuid",
            },
            "customer": {
                "view_name": "customer-detail",
                "lookup_field": "uuid",
            },
            "affiliate": {
                "view_name": "customer-detail",
                "lookup_field": "uuid",
            },
        }


class CreateCustomerAffiliateSerializer(
    core_serializers.ConditionalUniqueValidatedInSerializerMixin,
    CustomerAffiliateSerializer,
):
    def get_from_attrs_or_instance(self, attrs, field_name, default=None):
        return attrs.get(field_name, getattr(self.instance, field_name, default))

    def validate(self, attrs):
        customer = self.get_from_attrs_or_instance(attrs, "customer")
        affiliate = self.get_from_attrs_or_instance(attrs, "affiliate")
        start_date = self.get_from_attrs_or_instance(attrs, "start_date")
        end_date = self.get_from_attrs_or_instance(attrs, "end_date")
        is_active = self.get_from_attrs_or_instance(attrs, "is_active", True)

        if customer == affiliate:
            raise exceptions.ValidationError(
                _("An organization cannot be its own affiliate.")
            )

        if start_date and end_date and end_date <= start_date:
            raise exceptions.ValidationError(
                {"end_date": _("End date must be after the start date.")}
            )

        if is_active:
            self.validate_single_active_link(customer)

        return attrs

    def validate_single_active_link(self, customer):
        active_links = models.CustomerAffiliate.objects.filter(
            customer=customer, is_active=True
        )
        if self.instance:
            active_links = active_links.exclude(pk=self.instance.pk)
        existing = active_links.select_related("affiliate").first()
        if existing:
            raise exceptions.ValidationError(
                _(
                    "%(customer)s is already referred by %(affiliate)s. "
                    "Deactivate that link before activating another one."
                )
                % {"customer": customer.name, "affiliate": existing.affiliate.name}
            )


class AffiliateFeeAccrualSerializer(serializers.ModelSerializer):
    """Affiliate-facing accrual representation.

    Deliberately exposes only the fee amount, the invoice period and the
    referred customer name — never the invoice object itself, so affiliate
    users cannot see what the referred customer bought.
    """

    customer_name = serializers.ReadOnlyField(source="affiliate_link.customer.name")
    affiliate_uuid = serializers.UUIDField(
        read_only=True, source="affiliate_link.affiliate.uuid"
    )
    invoice_year = serializers.IntegerField(read_only=True, source="invoice.year")
    invoice_month = serializers.IntegerField(read_only=True, source="invoice.month")

    class Meta:
        model = models.AffiliateFeeAccrual
        fields = (
            "uuid",
            "amount",
            "customer_name",
            "affiliate_uuid",
            "invoice_year",
            "invoice_month",
            "created",
        )


class AffiliateEarningsMonthSerializer(serializers.Serializer):
    year = serializers.IntegerField()
    month = serializers.IntegerField()
    amount = serializers.DecimalField(max_digits=16, decimal_places=5)


class AffiliateEarningsSerializer(serializers.Serializer):
    total_earned = serializers.DecimalField(max_digits=16, decimal_places=5)
    withdrawable_balance = serializers.DecimalField(max_digits=16, decimal_places=5)
    per_month = AffiliateEarningsMonthSerializer(many=True)
    upcoming = AffiliateEarningsMonthSerializer(
        allow_null=True,
        help_text=_(
            "Fee the current month is expected to earn from the referred "
            "customer's open invoice, on the base an accrual uses: the net "
            "price after estimated volume discounts and credit compensation, "
            "plus what paid credit covers. Null when the month will earn "
            "nothing on this link. Not yet accrued: the amount changes until "
            "month close."
        ),
    )


class WithdrawableAdjustmentSerializer(serializers.Serializer):
    """Staff input for a manual adjustment of the withdrawable credit part."""

    amount = serializers.DecimalField(max_digits=16, decimal_places=5)
    comment = serializers.CharField()

    def validate_amount(self, value):
        if value == 0:
            raise serializers.ValidationError(_("Amount must not be zero."))
        return value

    def validate_comment(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError(_("A comment is required."))
        return value


class CreditTopUpSerializer(serializers.Serializer):
    """Staff input recording a customer prepayment as paid credit, or
    reversing one with a negative amount."""

    amount = serializers.DecimalField(
        max_digits=16,
        decimal_places=5,
        help_text="Positive to record a prepayment, negative to reverse one.",
    )
    comment = serializers.CharField()
    payment_reference = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="Bank transfer or payment identifier, kept in the ledger "
        "comment. Not checked for repeats; send external_reference for that.",
    )
    external_reference = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="The sender's unique identifier for this top-up, e.g. an ERP "
        "payment ID. A repeat with the same amount returns the credit "
        "unchanged; with another amount it is refused. A reversal needs a "
        "reference of its own.",
    )

    def validate_amount(self, value):
        if not value:
            raise serializers.ValidationError(_("Amount must not be zero."))
        return value

    def validate_comment(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError(_("A comment is required."))
        return value


class CreditReclassificationSerializer(serializers.Serializer):
    """Staff input marking part of the granted credit as paid."""

    amount = serializers.DecimalField(max_digits=16, decimal_places=5)
    comment = serializers.CharField()

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError(_("Amount must be positive."))
        return value

    def validate_comment(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError(_("A comment is required."))
        return value


# Formats a change by kind of credit as the ledger formats its amounts.
KIND_CHANGE_FIELD = serializers.DecimalField(max_digits=16, decimal_places=5)


class CreditTransactionSerializer(serializers.ModelSerializer):
    """Read-only ledger entry: the trace of how a credit's value changed."""

    transaction_type_display = serializers.CharField(
        source="get_transaction_type_display", read_only=True
    )
    channel_display = serializers.CharField(
        source="get_channel_display", read_only=True
    )
    # Resolved through the model, because a row moves either the organization
    # balance or a project allocation, and null once a deleted allocation has
    # taken the path back to the organization with it.
    customer_uuid = serializers.UUIDField(
        source="customer.uuid", read_only=True, allow_null=True
    )
    customer_name = serializers.CharField(
        source="customer.name", read_only=True, allow_null=True
    )
    # How the row moved each kind of an organization credit: the lots it
    # opened less what it drew from lots. A compensation can draw on granted
    # and paid credit at once, and a reclassification is a granted draw paired
    # with a paid inflow. Null on a project allocation's rows, which have no
    # lots; zero on rows recorded before lots existed.
    granted_change = serializers.SerializerMethodField()
    paid_change = serializers.SerializerMethodField()
    earned_change = serializers.SerializerMethodField()

    def _kind_changes(self, row: models.CreditTransaction) -> dict | None:
        if not row.credit_id:
            return None
        changes = getattr(row, "_kind_changes", None)
        if changes is None:
            changes = dict.fromkeys(models.CreditLot.DRAW_ORDER, Decimal(0))
            for lot in row.opened_lots.all():
                changes[lot.kind] += lot.amount
            for draw in row.lot_draws.all():
                changes[draw.lot.kind] -= draw.amount
            row._kind_changes = changes
        return changes

    def _change(self, row, kind) -> str | None:
        changes = self._kind_changes(row)
        if changes is None:
            return None
        return KIND_CHANGE_FIELD.to_representation(changes[kind])

    @extend_schema_field(
        serializers.DecimalField(max_digits=16, decimal_places=5, allow_null=True)
    )
    def get_granted_change(self, row) -> str | None:
        return self._change(row, models.CreditLot.Kinds.GRANTED)

    @extend_schema_field(
        serializers.DecimalField(max_digits=16, decimal_places=5, allow_null=True)
    )
    def get_paid_change(self, row) -> str | None:
        return self._change(row, models.CreditLot.Kinds.PAID)

    @extend_schema_field(
        serializers.DecimalField(max_digits=16, decimal_places=5, allow_null=True)
    )
    def get_earned_change(self, row) -> str | None:
        return self._change(row, models.CreditLot.Kinds.EARNED)

    class Meta:
        model = models.CreditTransaction
        fields = (
            "uuid",
            "created",
            "amount",
            "granted_change",
            "paid_change",
            "earned_change",
            "transaction_type",
            "transaction_type_display",
            "comment",
            "channel",
            "channel_display",
            "external_reference",
            "customer_uuid",
            "customer_name",
            # Denormalised on the row, so a project keeps its drawdown in the
            # response after its allocation is gone.
            "project_uuid",
            "project_name",
            # The month the movement belongs to, which is not the month it was
            # recorded in: a roll-back and a re-run both land in the month they
            # are about.
            "billing_period",
        )


def load_project_credits(projects, ctx):
    """Each project's credit; left out of the project for whom the
    organization keeps it from (``project_billing_visibility``) and for a
    reader through a read-only grant only."""
    project_ids = [project.pk for project in projects]
    hidden = structure_serializers.project_read_only_only_ids(ctx, project_ids)
    hidden = hidden | structure_managers.get_credit_concealed_project_ids(
        ctx.user, [pid for pid in project_ids if pid not in hidden]
    )
    credits: dict = dict.fromkeys(hidden, contributions.OMIT)
    credits.update(
        models.ProjectCredit.objects.filter(
            project_id__in=[pid for pid in project_ids if pid not in hidden]
        ).values_list("project_id", "value")
    )
    return credits


PROJECT_CREDIT = contributions.Contribution(
    key="invoices.project_credit",
    load=load_project_credits,
    fields={
        "project_credit": contributions.Projection(
            contributions.ValueField(schema=serializers.FloatField(allow_null=True))
        )
    },
)


@dataclass(frozen=True)
class CustomerCredits:
    credit: Decimal
    allocated_to_projects: Decimal

    @property
    def unallocated(self) -> Decimal:
        return self.credit - self.allocated_to_projects


def load_customer_credits(customers, ctx):
    """Each organization's credit and how much of it its projects hold. An
    organization without credit is left out, so both fields show ``None``."""
    ids = [customer.pk for customer in customers]
    allocated = dict(
        models.ProjectCredit.objects.filter(project__customer_id__in=ids)
        .values("project__customer_id")
        .annotate(total=Sum("value"))
        .values_list("project__customer_id", "total")
    )
    return {
        customer_id: CustomerCredits(value, allocated.get(customer_id) or Decimal(0))
        for customer_id, value in models.CustomerCredit.objects.filter(
            customer_id__in=ids
        ).values_list("customer_id", "value")
    }


def load_affiliate_links(customers, ctx):
    """The organizations that are the affiliate on at least one link."""
    return {
        customer_id: True
        for customer_id in models.CustomerAffiliate.objects.filter(
            affiliate_id__in=[customer.pk for customer in customers]
        )
        .values_list("affiliate_id", flat=True)
        .distinct()
    }


CREDIT_FIELD = contributions.ValueField(schema=serializers.CharField(allow_null=True))

CUSTOMER_CREDIT = contributions.Contribution(
    key="invoices.credit",
    load=load_customer_credits,
    fields={
        "customer_credit": contributions.Projection(
            CREDIT_FIELD, get=attrgetter("credit")
        ),
        "customer_unallocated_credit": contributions.Projection(
            CREDIT_FIELD, get=attrgetter("unallocated")
        ),
    },
)


def load_project_policy_project_credits(policies, ctx):
    """Each project-scoped policy's project credit (``None`` when unallocated)."""
    project_ids = {policy.scope_id for policy in policies if policy.scope_id}
    if not project_ids:
        return {}
    by_project = dict(
        models.ProjectCredit.objects.filter(project_id__in=project_ids).values_list(
            "project_id", "value"
        )
    )
    return {
        policy.pk: by_project[policy.scope_id]
        for policy in policies
        if policy.scope_id in by_project
    }


def _customers_allowing_credit_view(customers, ctx) -> set[int]:
    """Customer IDs whose organization-wide credit ``ctx.user`` may see.

    Staff, support, and contextless serializer calls see every customer's
    credit; otherwise the caller needs owner access (within PAT bindings) or
    ``PermissionEnum.VIEW_CUSTOMER_ACCOUNTING`` on the customer.
    """
    user = ctx.user
    if user is None or user.is_staff or user.is_support:
        return set(customers)
    if not user.is_authenticated:
        return set()
    owner_customer_ids = set(get_connected_customers(user, RoleEnum.CUSTOMER_OWNER))
    role_index = build_role_index(
        user,
        [
            (PermissionEnum.VIEW_CUSTOMER_ACCOUNTING, customer)
            for customer in customers.values()
        ],
    )
    request = ctx.request
    return {
        customer_id
        for customer_id, customer in customers.items()
        if (customer_id in owner_customer_ids and check_pat_binding(request, customer))
        or has_permission(
            request,
            PermissionEnum.VIEW_CUSTOMER_ACCOUNTING,
            customer,
            role_index=role_index,
        )
    }


def load_project_policy_customer_credits(policies, ctx):
    """Each project-scoped policy's organization credit.

    Project roles can list project policies, but the organization's credit
    describes the whole organization, so it stays with owners (within PAT
    bindings) and with roles that may view its accounting, matching
    ``ProjectCreditSerializer``.
    """
    customers = {
        policy.scope.customer_id: policy.scope.customer
        for policy in policies
        if policy.scope_id
    }
    if not customers:
        return {}
    allowed_customer_ids = _customers_allowing_credit_view(customers, ctx)
    by_customer = (
        dict(
            models.CustomerCredit.objects.filter(
                customer_id__in=allowed_customer_ids
            ).values_list("customer_id", "value")
        )
        if allowed_customer_ids
        else {}
    )
    result = {}
    for policy in policies:
        if not policy.scope_id:
            continue
        customer_id = policy.scope.customer_id
        if customer_id not in allowed_customer_ids:
            result[policy.pk] = contributions.OMIT
        elif customer_id in by_customer:
            result[policy.pk] = by_customer[customer_id]
    return result


def load_customer_policy_credits(policies, ctx):
    """Each customer-scoped policy's organization credit (``None`` when absent)."""
    customer_ids = {policy.scope_id for policy in policies if policy.scope_id}
    if not customer_ids:
        return {}
    by_customer = dict(
        models.CustomerCredit.objects.filter(customer_id__in=customer_ids).values_list(
            "customer_id", "value"
        )
    )
    return {
        policy.pk: by_customer[policy.scope_id]
        for policy in policies
        if policy.scope_id in by_customer
    }


PROJECT_POLICY_PROJECT_CREDIT = contributions.Contribution(
    key="invoices.project_policy_project_credit",
    load=load_project_policy_project_credits,
    fields={"project_credit": contributions.Projection(CREDIT_FIELD)},
)

PROJECT_POLICY_CUSTOMER_CREDIT = contributions.Contribution(
    key="invoices.project_policy_customer_credit",
    load=load_project_policy_customer_credits,
    fields={"customer_credit": contributions.Projection(CREDIT_FIELD)},
)

CUSTOMER_POLICY_CREDIT = contributions.Contribution(
    key="invoices.customer_policy_credit",
    load=load_customer_policy_credits,
    fields={"customer_credit": contributions.Projection(CREDIT_FIELD)},
)

# The affiliate earnings view is only relevant to an organization that is
# itself an affiliate on at least one link; the flag lets the UI hide it
# otherwise. Skipped entirely when the affiliate program is disabled.
CUSTOMER_AFFILIATE_LINKS = contributions.Contribution(
    key="invoices.affiliate_links",
    load=load_affiliate_links,
    visible=lambda ctx: InvoiceSettings.load().affiliates_enabled,
    fields={
        "has_affiliate_links": contributions.Projection(
            serializers.BooleanField(read_only=True), default=False
        )
    },
)

CUSTOMER_VAT = contributions.Contribution(
    key="invoices.customer_vat",
    load=vat.load_customer_vat,
    visible=lambda ctx: OrganizationSettings.load().vat_taxation_enabled,
    fields={
        "vat_percent": contributions.Projection(
            serializers.DecimalField(
                max_digits=4,
                decimal_places=2,
                read_only=True,
                allow_null=True,
                help_text="VAT percent calculated from EU VAT rules, when VAT taxation is on.",
            ),
            get=itemgetter(0),
        ),
        "vat_rule": contributions.Projection(
            serializers.CharField(
                read_only=True,
                allow_null=True,
                help_text="Which EU VAT rule picked vat_percent, or why it cannot be calculated.",
            ),
            get=itemgetter(1),
        ),
    },
)


class InvoiceStatsOfferingSerializer(serializers.Serializer):
    offering_name = serializers.CharField(read_only=True)
    aggregated_price = serializers.FloatField(read_only=True)
    aggregated_tax = serializers.FloatField(read_only=True)
    aggregated_total = serializers.FloatField(read_only=True)
    service_category_title = serializers.CharField(read_only=True)
    service_provider_name = serializers.CharField(read_only=True)
    service_provider_uuid = serializers.UUIDField(read_only=True)


class InvoiceStatsSerializer(serializers.ListSerializer):
    child = InvoiceStatsOfferingSerializer(read_only=True)


class InvoiceGrowthCustomerPeriodSerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True)
    periods = serializers.ListField(read_only=True, child=serializers.FloatField())


class InvoiceGrowthSerializer(serializers.Serializer):
    periods = serializers.ListField(read_only=True, child=serializers.CharField())
    total_periods = serializers.ListField(
        read_only=True, child=serializers.FloatField()
    )
    other_periods = serializers.ListField(
        read_only=True, child=serializers.FloatField()
    )
    customer_periods = InvoiceGrowthCustomerPeriodSerializer(many=True)


class InvoiceCostItemSerializer(serializers.Serializer):
    name = serializers.CharField(read_only=True)
    unit_price = serializers.DecimalField(
        read_only=True, max_digits=20, decimal_places=10
    )
    unit = serializers.CharField(read_only=True)
    quantity = serializers.DecimalField(
        read_only=True, max_digits=20, decimal_places=10
    )
    measured_unit = serializers.CharField(read_only=True)
    price = serializers.FloatField(read_only=True)


class InvoiceCostSerializer(serializers.Serializer):
    price = serializers.FloatField(read_only=True)
    # Credit compensation drawn for the period (always <= 0). Distinct from
    # `price`, which nets compensation against incurred cost and can read ~0
    # in a month where credit happens to fully offset usage.
    compensation = serializers.FloatField(read_only=True, default=0)
    # Gross charges for the period, before any credit is applied. The costs
    # action has always returned this alongside `price` and `compensation`;
    # declaring it keeps generated clients from having to read it untyped.
    incurred = serializers.FloatField(read_only=True, default=0)
    year = serializers.IntegerField(read_only=True)
    month = serializers.IntegerField(read_only=True)
    items = InvoiceCostItemSerializer(many=True, required=False)


class CostsForPeriodSerializer(serializers.Serializer):
    total_price = serializers.CharField(read_only=True)
    start_date = serializers.DateField(read_only=True)
    end_date = serializers.DateField(read_only=True)


class CustomerCreditConsumptionSerializer(serializers.Serializer):
    date = serializers.DateField(read_only=True)
    price = serializers.DecimalField(
        read_only=True, max_digits=PRICE_MAX_DIGITS, decimal_places=2
    )


class ImportUsageItemSerializer(serializers.Serializer):
    customer_name = serializers.CharField(required=False, allow_blank=True)
    customer_uuid = serializers.UUIDField(required=False)
    name = serializers.CharField(required=True)
    unit_price = serializers.DecimalField(
        max_digits=PRICE_MAX_DIGITS, decimal_places=PRICE_DECIMAL_PLACES
    )
    article_code = serializers.CharField(required=False, allow_blank=True)
    service_provider_name = serializers.CharField(required=False, allow_blank=True)
    offering_name = serializers.CharField(required=False, allow_blank=True)
    plan_name = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        if not attrs.get("customer_name") and not attrs.get("customer_uuid"):
            raise serializers.ValidationError(
                _("Either customer_name or customer_uuid must be provided.")
            )
        return attrs


class ImportUsageSerializer(serializers.Serializer):
    year = serializers.IntegerField(min_value=2000, max_value=2100)
    month = serializers.IntegerField(min_value=1, max_value=12)
    items = ImportUsageItemSerializer(many=True)

    def validate_items(self, value):
        if not value:
            raise serializers.ValidationError(_("At least one item is required."))
        return value


class ImportUsageErrorSerializer(serializers.Serializer):
    customer_name = serializers.CharField()
    reason = serializers.CharField()


class ImportUsageResponseSerializer(serializers.Serializer):
    created = serializers.IntegerField()
    skipped = serializers.IntegerField()
    errors = ImportUsageErrorSerializer(many=True)
