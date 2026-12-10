from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.forms.models import ModelForm
from django.shortcuts import redirect
from django.urls import resolve, reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from modeltranslation import admin as modeltranslation_admin
from rest_framework import exceptions as rf_exceptions
from reversion.admin import VersionAdmin

from waldur_core.core import admin as core_admin
from waldur_core.core import utils as core_utils
from waldur_core.core.admin import (
    ExecutorAdminAction,
    format_json_field,
)
from waldur_core.core.admin_filters import RelatedOnlyDropdownFilter
from waldur_core.structure.models import (
    PrivateServiceSettings,
    ServiceSettings,
    SharedServiceSettings,
)
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.enums import OfferingStates, ResourceStates
from waldur_mastermind.marketplace.resources import utils as resources_utils

from . import billing_mode, executors, hooks, models


class ServiceProviderAdmin(admin.ModelAdmin):
    list_display = ("uuid", "customer", "created")


class AttributeOptionInline(admin.TabularInline):
    model = models.AttributeOption


class AttributeAdmin(admin.ModelAdmin):
    inlines = [AttributeOptionInline]
    list_display = (
        "title",
        "get_category",
        "section",
        "type",
        "key",
        "required",
    )
    list_filter = ("section",)
    ordering = ("section", "title")

    def get_category(self, obj):
        return obj.section.category

    get_category.short_description = _("Category")
    get_category.admin_order_field = "section__category__title"


class AttributeInline(admin.TabularInline):
    model = models.Attribute


class SectionAdmin(admin.ModelAdmin):
    inlines = [AttributeInline]
    list_display = ("title", "category", "key")


class SectionInline(admin.TabularInline):
    model = models.Section


class CategoryColumnInline(admin.TabularInline):
    model = models.CategoryColumn
    list_display = ("index", "title", "attribute", "widget")


class CategoryComponentInline(admin.TabularInline):
    model = models.CategoryComponent


class CategoryAdmin(modeltranslation_admin.TranslationAdmin):
    list_display = (
        "title",
        "uuid",
    )
    inlines = [SectionInline, CategoryColumnInline, CategoryComponentInline]


class CategoryInline(admin.TabularInline):
    model = models.Category


class CategoryGroupAdmin(modeltranslation_admin.TranslationAdmin):
    model = models.CategoryGroup
    list_display = (
        "title",
        "uuid",
    )
    inlines = [CategoryInline]


class OfferingGroupAdmin(admin.ModelAdmin):
    model = models.OfferingGroup
    list_display = ("title", "customer", "uuid")
    list_filter = ("customer",)
    search_fields = ("title", "description", "customer__name")
    raw_id_fields = ("customer",)


class PosixIdPoolAdmin(admin.ModelAdmin):
    model = models.PosixIdPool
    list_display = (
        "scope",
        "customer",
        "min_uid",
        "max_uid",
        "next_uid",
        "min_gid",
        "max_gid",
        "next_gid",
        "min_group_gid",
        "max_group_gid",
        "next_group_gid",
    )
    raw_id_fields = ("service_provider", "offering")


class ServiceProviderProjectGroupAdmin(admin.ModelAdmin):
    model = models.ServiceProviderProjectGroup
    list_display = ("name", "gid", "service_provider", "project", "created")
    search_fields = ("name", "project__name")
    raw_id_fields = ("service_provider", "project")
    # The GID is owned by the POSIX identity ledger, and the provider, the
    # project and the name are what the directory keys on: change the GID
    # through the API, leave the rest alone.
    readonly_fields = ("service_provider", "project", "name", "gid")


class PosixIdentityAdmin(admin.ModelAdmin):
    model = models.PosixIdentity
    list_display = (
        "uid",
        "gid",
        "pool",
        "user",
        "offering",
        "released_at",
        "recyclable",
    )
    list_filter = ("recyclable",)
    raw_id_fields = ("pool", "offering", "user")
    actions = ["return_values_to_the_pool"]

    @admin.action(description="Return withheld values to the pool")
    def return_values_to_the_pool(self, request, queryset):
        """Clear the recycling hold on released identities.

        The retrofit and the re-point action free values that are still stamped
        on files in the provider's filesystem, so they are withheld from
        recycling until an operator confirms the filesystem has been reconciled.
        This is that confirmation.
        """
        count = queryset.filter(released_at__isnull=False, recyclable=False).update(
            recyclable=True
        )
        self.message_user(request, f"{count} value(s) returned to their pool.")


class ScreenshotsInline(admin.StackedInline):
    model = models.Screenshot
    classes = ["collapse"]
    fields = ("name", "description", "image")
    extra = 1


class OrganizationGroupsInline(admin.StackedInline):
    model = models.Offering.organization_groups.through
    classes = ["collapse"]
    extra = 1


class PlansInline(admin.StackedInline):
    model = models.Plan
    classes = ["collapse"]
    fields = (
        "name",
        "description",
        "unit_price",
        "unit",
        "article_code",
        "archived",
        "max_amount",
    )
    extra = 1


class OfferingEndpointsOrganizationGroupsInline(admin.StackedInline):
    model = models.OfferingAccessEndpoint
    classes = ["collapse"]
    extra = 1


class ResourceEndpointsOrganizationGroupsInline(admin.StackedInline):
    model = models.ResourceAccessEndpoint
    classes = ["collapse"]
    extra = 1


class ConnectedResourceMixin:
    """
    Protects object from modification if there are connected resources.
    """

    protected_fields = ()

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj and obj.has_connected_resources:
            return fields + self.protected_fields
        else:
            return fields

    def has_delete_permission(self, request, obj=None):
        if request.user.is_staff:
            return True
        if obj and obj.has_connected_resources:
            return False
        return True


class ParentInlineMixin:
    """Mixin to get parent object from request in Django admin inline views."""

    def get_parent_object_from_request(self, request):
        """
        Returns the parent object from the request or None.

        Note that this only works for Inlines, because the `parent_model`
        is not available in the regular admin.ModelAdmin as an attribute.
        """
        resolved = resolve(request.path_info)
        if resolved.args:
            return self.parent_model.objects.get(pk=resolved.args[0])
        return None


class PlanComponentInline(
    ConnectedResourceMixin, ParentInlineMixin, admin.TabularInline
):
    model = models.PlanComponent
    classes = ["collapse"]
    protected_fields = ("component", "amount", "price")

    def has_add_permission(self, request, obj=None):
        plan = self.get_parent_object_from_request(request)
        if plan and plan.has_connected_resources:
            return False
        else:
            return True

    def get_extra(self, request, obj=None, **kwargs):
        plan = self.get_parent_object_from_request(request)
        if plan and plan.has_connected_resources:
            return 0
        else:
            return super().get_extra(request, obj, **kwargs)


class PlanOrganizationGroupsInline(admin.StackedInline):
    model = models.Plan.organization_groups.through
    verbose_name = _("organization group")
    verbose_name_plural = _("organization groups")
    classes = ["collapse"]
    extra = 1


class PlanAdminForm(ModelForm):
    """Same rules as the API: a mode needs builtin components and is frozen
    while resources use the plan."""

    def clean_billing_mode(self):
        mode = self.cleaned_data.get("billing_mode")
        offering = self.instance.offering if self.instance.pk else None
        if offering is None:
            return mode
        error = billing_mode.plan_billing_mode_problem(offering, mode, self.instance)
        if error:
            raise ValidationError(error)
        return mode


class PlanAdmin(ConnectedResourceMixin, VersionAdmin, admin.ModelAdmin):
    form = PlanAdminForm
    list_display = (
        "name",
        "offering",
        "archived",
        "billing_mode",
        "unit",
        "unit_price",
    )
    list_filter = ("offering", "archived", "billing_mode")
    search_fields = ("name", "offering__name")
    inlines = [PlanComponentInline, PlanOrganizationGroupsInline]
    protected_fields = ("unit", "unit_price", "article_code")
    readonly_fields = ("scope_link", "backend_id", "offering_uuid")
    fields = (
        "name",
        "description",
        "unit",
        "unit_price",
        "article_code",
        "max_amount",
        "archived",
        "billing_mode",
    ) + readonly_fields

    def scope_link(self, obj):
        return get_admin_link_for_scope(obj.scope)

    def offering_uuid(self, obj):
        if obj:
            return obj.offering.uuid.hex

    scope_link.short_description = "Scope"


class OfferingComponentInline(admin.StackedInline):
    model = models.OfferingComponent
    classes = ["collapse"]
    extra = 1


def get_admin_url_for_scope(scope):
    if isinstance(scope, ServiceSettings):
        model = scope.shared and SharedServiceSettings or PrivateServiceSettings
    else:
        model = scope
    return reverse(
        f"admin:{scope._meta.app_label}_{model._meta.model_name}_change",
        args=[scope.id],
    )


def get_admin_link_for_scope(scope):
    return format_html('<a href="{}">{}</a>', get_admin_url_for_scope(scope), scope)


class OfferingUserInline(admin.TabularInline):
    model = models.OfferingUser
    fields = ("user", "username", "created")
    # A <select> of every active user, repeated once per row plus the blank
    # row, exceeds the Gunicorn worker timeout on deployments with thousands
    # of users. The lookup popup searches the user admin instead.
    raw_id_fields = ("user",)
    # username is read-only because a provider-backed account's is owned by its
    # ServiceProviderAccount and the model refuses a write here. Read-only for
    # every row rather than conditionally: the inline is a view onto one
    # offering's accounts, some backed and some not, and a field that is
    # editable on some rows and not others is worse than one that never is.
    readonly_fields = ("created", "username")
    extra = 1


class OfferingUserGroupInline(admin.StackedInline):
    model = models.OfferingUserGroup
    extra = 1

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        object_id = request.resolver_match.kwargs.get("object_id")
        if db_field.name == "projects" and object_id:
            offering = models.Offering.objects.get(id=object_id)
            projects = resources_utils.get_offering_projects(offering)
            kwargs["queryset"] = projects
        return super().formfield_for_manytomany(db_field, request, **kwargs)


class OfferingAdmin(VersionAdmin, admin.ModelAdmin):
    inlines = [
        ScreenshotsInline,
        PlansInline,
        OfferingEndpointsOrganizationGroupsInline,
        OfferingComponentInline,
        OfferingUserInline,
        OrganizationGroupsInline,
        OfferingUserGroupInline,
    ]
    list_display = (
        "name",
        "uuid",
        "customer",
        "state",
        "type",
        "category",
        "billable",
        "created",
    )
    list_filter = (
        "state",
        "shared",
        "billable",
        "type",
        ("customer", RelatedOnlyDropdownFilter),
        ("category", RelatedOnlyDropdownFilter),
    )
    date_hierarchy = "created"
    search_fields = ("name", "uuid")
    fields = (
        "uuid",
        "state",
        "customer",
        "category",
        "name",
        "description",
        "full_description",
        "country",
        "privacy_policy_link",
        "helpdesk_url",
        "documentation_url",
        "thumbnail",
        "attributes",
        "options",
        "plugin_options",
        "secret_options",
        "shared",
        "billable",
        "type",
        "scope_link",
        "vendor_details",
        "getting_started",
        "integration_guide",
        "paused_reason",
        "datacite_doi",
        "citation_count",
        "latitude",
        "longitude",
        "image",
    )
    readonly_fields = (
        "scope_link",
        "citation_count",
        "uuid",
        "secret_options",
    )

    def scope_link(self, obj):
        if obj.scope:
            return format_html(
                '<a href="{}">{}</a>', get_admin_url_for_scope(obj.scope), obj.scope
            )

    actions = [
        "activate",
        "datacite_registration",
        "datacite_update",
        "link_doi_with_collection",
        "offering_referrals_pull",
    ]

    def activate(self, request, queryset):
        valid_states = [
            OfferingStates.DRAFT,
            OfferingStates.PAUSED,
            OfferingStates.ARCHIVED,
            OfferingStates.UNAVAILABLE,
        ]
        count = 0
        refused = []
        for offering in queryset.filter(state__in=valid_states):
            try:
                catalog_services.change_offering_state(
                    offering=offering, action="activate", actor=request.user
                )
            except rf_exceptions.ValidationError:
                # An archived offering, or one without plans, cannot be
                # activated; the others still are.
                refused.append(offering.name)
            else:
                count += 1

        message = ngettext(
            "One offering has been activated.",
            "%(count)d offerings have been activated.",
            count,
        )
        message = message % {"count": count}

        self.message_user(request, message)
        if refused:
            self.message_user(
                request,
                _("These offerings could not be activated: %(names)s.")
                % {"names": ", ".join(refused)},
                messages.WARNING,
            )

    activate.short_description = _("Activate offerings")

    def _get_pid_provider(self, request):
        provider = hooks.pid_actions.get()
        if provider is None:
            self.message_user(
                request,
                _("Datacite PID integration is not configured."),
                messages.WARNING,
            )
        return provider

    def datacite_registration(self, request, queryset):
        provider = self._get_pid_provider(request)
        if provider is None:
            return
        queryset = queryset.filter(datacite_doi="")

        for offering in queryset.all():
            provider.create_doi(offering)

        count = queryset.count()
        message = ngettext(
            "One offering has been scheduled for datacite registration.",
            "%(count)d offerings have been scheduled for datacite registration.",
            count,
        )
        message = message % {"count": count}

        self.message_user(request, message)

    datacite_registration.short_description = _("Register in Datacite")

    def datacite_update(self, request, queryset):
        provider = self._get_pid_provider(request)
        if provider is None:
            return
        queryset = queryset.exclude(datacite_doi="")

        for offering in queryset.all():
            provider.update_doi(offering)

        count = queryset.count()
        message = ngettext(
            "One offering has been scheduled for updating Datacite registration data.",
            "%(count)d offerings have been scheduled for updating Datacite registration data.",
            count,
        )
        message = message % {"count": count}

        self.message_user(request, message)

    datacite_update.short_description = _("Update data of Datacite registration")

    def link_doi_with_collection(self, request, queryset):
        provider = self._get_pid_provider(request)
        if provider is None:
            return
        queryset = queryset.exclude(datacite_doi="")

        for offering in queryset.all():
            serialized_offering = core_utils.serialize_instance(offering)
            provider.schedule_link_doi_with_collection(serialized_offering)

        count = queryset.count()
        message = ngettext(
            "One offering has been scheduled for linking with collection.",
            "%(count)d offerings have been scheduled for linking with collection.",
            count,
        )
        message = message % {"count": count}

        self.message_user(request, message)

    link_doi_with_collection.short_description = _("Link with Datacite Collection")

    def offering_referrals_pull(self, request, queryset):
        provider = self._get_pid_provider(request)
        if provider is None:
            return
        queryset.exclude(datacite_doi="")

        for offering in queryset.all():
            serialized_offering = core_utils.serialize_instance(offering)
            provider.schedule_update_referrable(serialized_offering)

        count = queryset.count()

        message = ngettext(
            "Offering has been scheduled for referrals pull.",
            "%(count)d offerings have been scheduled for referrals pull.",
            count,
        )
        message = message % {"count": count}

        self.message_user(request, message)

    offering_referrals_pull.short_description = _("Pull referrals info for offering(s)")


class OfferingUserAdmin(admin.ModelAdmin):
    list_display = admin.ModelAdmin.list_display + (
        "offering",
        "user",
        "username",
    )
    # Only the user reveals it, through the API, where each reveal is logged.
    exclude = ("initial_password_ciphertext",)


class OrderAdmin(core_admin.ExtraActionsMixin, admin.ModelAdmin):
    list_display = ("uuid", "project", "created", "created_by", "state", "cost")
    search_fields = ("project__name", "resource__name", "uuid")
    fields = (
        "offering",
        "state",
        "attributes",
        "cost",
        "plan",
        "resource",
        "created_by",
        "consumer_reviewed_by",
        "consumer_reviewed_at",
        "provider_reviewed_by",
        "provider_reviewed_at",
        "project",
        "modified",
    )
    readonly_fields = (
        "offering",
        "attributes",
        "cost",
        "plan",
        "resource",
        "created",
        "modified",
        "created_by",
        "consumer_reviewed_by",
        "consumer_reviewed_at",
        "provider_reviewed_by",
        "provider_reviewed_at",
        "project",
    )

    list_filter = ("state", "created")
    ordering = ("-created",)

    def get_extra_actions(self):
        return []


class ResourceForm(ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and hasattr(self.instance, "offering"):
            # Filter marketplace resource plans by offering
            self.fields["plan"].queryset = self.fields["plan"].queryset.filter(
                offering=self.instance.offering
            )


class SharedOfferingFilter(admin.SimpleListFilter):
    title = _("shared offerings")
    parameter_name = "shared_offering"

    def lookups(self, request, model_admin):
        options = []

        for offering in models.Offering.objects.filter(shared=True):
            options.append([offering.pk, offering.name])

        return options

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(offering_id=self.value())
        else:
            return queryset


class RobotAccountInline(admin.StackedInline):
    model = models.RobotAccount
    extra = 1

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        object_id = request.resolver_match.kwargs.get("object_id")
        if db_field.name == "users" and object_id:
            resource = models.Resource.objects.get(id=object_id)
            users = accounts_utils.get_resource_users(resource)
            kwargs["queryset"] = users
        return super().formfield_for_manytomany(db_field, request, **kwargs)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        object_id = request.resolver_match.kwargs.get("object_id")
        if db_field.name == "responsible_user" and object_id:
            resource = models.Resource.objects.get(id=object_id)
            resource_users = accounts_utils.get_resource_users(resource)
            kwargs["queryset"] = resource_users
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class ResourceAdmin(core_admin.ExtraActionsMixin, VersionAdmin):
    form = ResourceForm
    list_display = ("uuid", "name", "project", "state", "category", "created")
    list_filter = (
        "state",
        ("project", RelatedOnlyDropdownFilter),
        ("offering", RelatedOnlyDropdownFilter),
        SharedOfferingFilter,
    )
    readonly_fields = (
        "scope_link",
        "project_link",
        "offering_link",
        "plan_link",
        "order_link",
        "formatted_attributes",
        "formatted_limits",
    )
    fields = readonly_fields + (
        "plan",
        "state",
        "downscaled",
        "restrict_member_access",
        "paused",
    )
    date_hierarchy = "created"
    search_fields = ("name", "uuid")
    inlines = (RobotAccountInline, ResourceEndpointsOrganizationGroupsInline)

    def category(self, obj):
        return obj.offering.category

    def scope_link(self, obj):
        return get_admin_link_for_scope(obj.scope)

    scope_link.short_description = "Scope"

    def project_link(self, obj):
        return get_admin_link_for_scope(obj.project)

    project_link.short_description = "Project"

    def offering_link(self, obj):
        return get_admin_link_for_scope(obj.offering)

    offering_link.short_description = "Offering"

    def plan_link(self, obj):
        return get_admin_link_for_scope(obj.plan)

    plan_link.short_description = "Plan"

    def order_link(self, obj: models.Resource):
        if not obj.id:
            return ""
        order = obj.creation_order
        if order:
            return get_admin_link_for_scope(order)
        else:
            return ""

    order_link.short_description = "Creation order"

    def formatted_attributes(self, obj):
        return format_json_field(obj.attributes)

    formatted_attributes.allow_tags = True
    formatted_attributes.short_description = "Attributes"

    def formatted_limits(self, obj):
        return format_json_field(obj.limits)

    formatted_limits.allow_tags = True
    formatted_limits.short_description = "Limits"

    class TerminateResources(ExecutorAdminAction):
        executor = executors.TerminateResourceExecutor
        short_description = "Terminate resources"
        confirmation_description = "The selected resources and related objects will be deleted. Back up your data."
        confirmation = True

        def validate(self, resource):
            if resource.state not in (ResourceStates.OK, ResourceStates.ERRED):
                raise ValidationError(_("Resource has to be in OK or ERRED state."))

        def get_execute_params(self, request, instance):
            return {"user": request.user}

    terminate_resources = TerminateResources()

    class RestoreLimits(ExecutorAdminAction):
        short_description = "Restore Openstack limits"
        confirmation_description = "Openstack limits will be restored."
        confirmation = True

        @property
        def executor(self):
            provider = hooks.openstack_admin.get()
            return provider.get_restore_limits_executor() if provider else None

        def execute(self, admin_class, request, queryset):
            if hooks.openstack_admin.get() is None:
                admin_class.message_user(
                    request,
                    _("OpenStack marketplace integration is not configured."),
                    messages.WARNING,
                )
                return
            return super().execute(admin_class, request, queryset)

        def validate(self, resource):
            if resource.state != ResourceStates.OK:
                raise ValidationError(_("Resource has to be in OK state."))

    restore_limits = RestoreLimits()

    @transaction.atomic
    def hard_delete_terminated(self, request, queryset):
        terminated = queryset.filter(state=ResourceStates.TERMINATED)
        count = terminated.count()
        if count == 0:
            self.message_user(
                request,
                _("No terminated resources in the selection."),
                messages.WARNING,
            )
            return
        terminated.delete()
        message = ngettext(
            "%(count)d terminated resource has been permanently removed.",
            "%(count)d terminated resources have been permanently removed.",
            count,
        )
        self.message_user(request, message % {"count": count}, messages.SUCCESS)

    hard_delete_terminated.short_description = _(
        "Hard delete selected terminated resources"
    )

    actions = ["terminate_resources", "restore_limits", "hard_delete_terminated"]

    def get_extra_actions(self):
        return [
            self.create_resources_for_lost_instances_and_volumes,
        ]

    def create_resources_for_lost_instances_and_volumes(self, request):
        provider = hooks.openstack_admin.get()
        if provider is None:
            self.message_user(
                request,
                _("OpenStack marketplace integration is not configured."),
                messages.WARNING,
            )
            return redirect(reverse("admin:marketplace_resource_changelist"))

        provider.schedule_create_lost_resources()
        self.message_user(
            request,
            _("Сreating resources for lost instances and volumes has been scheduled."),
        )
        return redirect(reverse("admin:marketplace_resource_changelist"))


class CategoryHelpArticleAdmin(admin.ModelAdmin):
    list_display = ("title", "url")
    search_fields = ("title",)


admin.site.register(models.ServiceProvider, ServiceProviderAdmin)
admin.site.register(models.Category, CategoryAdmin)
admin.site.register(models.CategoryGroup, CategoryGroupAdmin)
admin.site.register(models.OfferingGroup, OfferingGroupAdmin)
admin.site.register(models.PosixIdPool, PosixIdPoolAdmin)
admin.site.register(
    models.ServiceProviderProjectGroup, ServiceProviderProjectGroupAdmin
)
admin.site.register(models.PosixIdentity, PosixIdentityAdmin)
admin.site.register(models.Offering, OfferingAdmin)
admin.site.register(models.Section, SectionAdmin)
admin.site.register(models.Attribute, AttributeAdmin)
admin.site.register(models.Screenshot)
admin.site.register(models.Order, OrderAdmin)
admin.site.register(models.Plan, PlanAdmin)
admin.site.register(models.Resource, ResourceAdmin)
admin.site.register(models.OfferingUser, OfferingUserAdmin)
admin.site.register(models.CategoryHelpArticle, CategoryHelpArticleAdmin)


class ComponentUsagePollRecordAdmin(admin.ModelAdmin):
    list_display = (
        "resource",
        "component_type",
        "last_poll_time",
        "raw_usage",
        "elapsed_hours",
        "increment",
        "accumulated_total",
        "billing_period",
    )
    list_filter = ("billing_period",)
    search_fields = ("resource__name",)
    readonly_fields = (
        "resource",
        "component",
        "last_poll_time",
        "raw_usage",
        "elapsed_hours",
        "increment",
        "accumulated_total",
        "billing_period",
    )

    def component_type(self, obj):
        return obj.component.type

    component_type.short_description = "Component"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


admin.site.register(models.ComponentUsagePollRecord, ComponentUsagePollRecordAdmin)


class ResourceLimitChangeRequestAdmin(admin.ModelAdmin):
    list_display = (
        "resource",
        "state",
        "created_by",
        "created",
        "reviewed_by",
        "reviewed_at",
    )
    list_filter = ("state",)
    search_fields = ("resource__name",)
    readonly_fields = ("uuid", "created", "modified", "reviewed_at")


admin.site.register(models.ResourceLimitChangeRequest, ResourceLimitChangeRequestAdmin)
