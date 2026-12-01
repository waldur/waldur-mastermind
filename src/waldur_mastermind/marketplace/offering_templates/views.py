import contextlib

from django.apps import apps
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema
from rest_framework import exceptions as rf_exceptions
from rest_framework import response, status
from rest_framework.decorators import action

from waldur_core.core import access
from waldur_core.core import views as core_views
from waldur_core.core.middleware import skip_side_effects
from waldur_core.core.permissions import has_staff_access
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import has_permission, permission_factory
from waldur_core.structure import permissions as structure_permissions
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace import offering_templates
from waldur_mastermind.marketplace import permissions as marketplace_permissions
from waldur_mastermind.marketplace.catalog import views as catalog_views
from waldur_mastermind.marketplace.enums import (
    SITE_AGENT_OFFERING,
    normalize_offering_type,
)
from waldur_mastermind.marketplace.site_agent import consistency
from waldur_mastermind.marketplace.site_agent.serializers import (
    OfferingConfigurationFindingSerializer,
)

from . import filters, models, serializers


class _DryRunRollback(Exception):
    pass


class OfferingTemplateViewSet(core_views.ActionsViewSet):
    """Offering templates: complete offering setups a new offering starts from.

    Staff author them. Anyone who may create an offering for some organization
    lists and retrieves the published ones, with the public part of their
    document only.
    """

    queryset = models.OfferingTemplate.objects.all().select_related("created_by")
    serializer_class = serializers.OfferingTemplateSerializer
    lookup_field = "uuid"
    filter_backends = [DjangoFilterBackend]
    filterset_class = filters.OfferingTemplateFilter

    create_permissions = [structure_permissions.is_staff]
    update_permissions = [structure_permissions.is_staff]
    partial_update_permissions = [structure_permissions.is_staff]
    destroy_permissions = [structure_permissions.is_staff]

    @access.shows(
        "Staff see every template, a personal access token only with the "
        "staff scope; those holding OFFERING.CREATE on some organization see "
        "the published ones, a token only with OFFERING.CREATE among its "
        "permissions; anyone else sees none."
    )
    def get_queryset(self):
        queryset = super().get_queryset()
        if has_staff_access(self.request):
            return queryset
        if marketplace_permissions.may_create_offerings(self.request):
            return queryset.filter(is_published=True)
        return queryset.none()

    def perform_create(self, serializer):
        offering_templates.save_unique(
            lambda: serializer.save(created_by=self.request.user)
        )

    def perform_update(self, serializer):
        # edited_by is not a field: the serializer sets it on the instance,
        # and the version snapshot records it.
        offering_templates.save_unique(
            lambda: serializer.save(edited_by=self.request.user)
        )

    @extend_schema(
        summary="List the offering template presets",
        description=(
            "The offering templates shipped with this portal: starting points "
            "for a template, with whether a template already holds the name "
            "each would be loaded under."
        ),
        responses={200: serializers.OfferingTemplatePresetSerializer(many=True)},
    )
    @action(detail=False, methods=["get"], filter_backends=[], pagination_class=None)
    def presets(self, request):
        return response.Response(
            serializers.OfferingTemplatePresetSerializer(
                offering_templates.presets(), many=True
            ).data
        )

    presets_permissions = [structure_permissions.is_staff]

    @extend_schema(
        summary="Load offering template presets",
        description=(
            "Create an offering template from each preset given: a copy that "
            "keeps no link to the preset. Refused, with nothing created, when a "
            "template already holds the name a preset would be loaded under. "
            "The templates are published only if publish is set."
        ),
        request=serializers.LoadOfferingTemplatePresetSerializer,
        responses={200: serializers.LoadOfferingTemplatePresetResponseSerializer},
    )
    @action(detail=False, methods=["post"])
    def load_preset(self, request):
        serializer = serializers.LoadOfferingTemplatePresetSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        created = offering_templates.load_presets(
            serializer.validated_data["presets"],
            publish=serializer.validated_data["publish"],
            user=request.user,
        )
        return response.Response(
            serializers.LoadOfferingTemplatePresetResponseSerializer(
                {"created": len(created), "created_names": created}
            ).data,
            status=status.HTTP_200_OK,
        )

    load_preset_permissions = [structure_permissions.is_staff]
    load_preset_serializer_class = serializers.LoadOfferingTemplatePresetSerializer

    @extend_schema(
        summary="List the template's versions",
        description="Every version of the template's document, oldest first.",
        responses={200: serializers.OfferingTemplateVersionSerializer(many=True)},
    )
    @action(detail=True, methods=["get"], filter_backends=[], pagination_class=None)
    def versions(self, request, uuid=None):
        template = self.get_object()
        return response.Response(
            serializers.OfferingTemplateVersionSerializer(
                template.versions.select_related("created_by"), many=True
            ).data
        )

    versions_permissions = [structure_permissions.is_staff]

    def _importer(self):
        """The view import_offering runs in: an offering created from a
        template is imported, from the template's filled-in document, as any
        other. Its import methods read nothing of the view but the request."""
        return catalog_views.BaseProviderOfferingViewSet(
            request=self.request, kwargs={}, format_kwarg=None, action="import_offering"
        )

    @extend_schema(
        summary="Create an offering from the template",
        description=(
            "Create a draft offering for an organization from the template's "
            "current version: its document with the parameters filled in, "
            "imported as import_offering imports. Each parameter takes the "
            "value given or its default; a missing required value or a value "
            "that does not fit its declaration is refused, under "
            "parameters.<key>. The offering records the template, its version "
            "and the parameter values, and keeps no link to the template: a "
            "later edit of the template changes nothing in it. With dry_run, "
            "everything is checked and the filled-in document returned, and "
            "nothing is created. The site-agent consistency rules check the "
            "filled-in document: an error finding refuses the create, under "
            "findings; a dry run returns every finding. agent_roles replaces "
            "the template's role backends before the checks, and "
            "backend_settings is merged over the template's backend settings "
            "after them; a secret in it is refused, under backend_settings."
        ),
        request=serializers.OfferingTemplateCreateOfferingSerializer,
        responses={
            200: serializers.OfferingTemplateCreateOfferingResponseSerializer,
            201: serializers.OfferingTemplateCreateOfferingResponseSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def create_offering(self, request, uuid=None):
        template: models.OfferingTemplate = self.get_object()
        params = serializers.OfferingTemplateCreateOfferingSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        data = params.validated_data
        customer = data["customer"]
        # What import_offering takes: an offering template is a way of
        # writing an offering, not a permission to create one.
        if not has_permission(request, PermissionEnum.CREATE_OFFERING, customer):
            raise rf_exceptions.PermissionDenied(
                _("You do not have permission to create offerings for this customer.")
            )
        if template.offering_type != SITE_AGENT_OFFERING:
            refused = {}
            if data.get("agent_roles"):
                refused["agent_roles"] = [
                    _("Only site agent offerings have agent roles.")
                ]
            if data.get("backend_settings"):
                refused["backend_settings"] = [
                    _("Only site agent offerings have backend settings.")
                ]
            if refused:
                raise rf_exceptions.ValidationError(refused)
        document = template.document
        values = offering_templates.resolve_parameters(
            document.get(offering_templates.PARAMETERS_KEY) or [], data["parameters"]
        )
        filled = offering_templates.fill_document(document, values)
        if data.get("agent_roles"):
            filled["agent_configuration"] = offering_templates.with_agent_roles(
                filled.get("agent_configuration") or {}, data["agent_roles"]
            )
        # After the roles, so that the settings are checked against the
        # backends chosen; who may set them is checked with the rest of the
        # configuration, as the offering is imported.
        if data.get("backend_settings"):
            filled["agent_configuration"] = offering_templates.with_backend_settings(
                filled.get("agent_configuration") or {}, data["backend_settings"]
            )
        filled["offering"] = {
            **(filled.get("offering") or {}),
            "name": data["name"],
            "type": template.offering_type,
        }
        Offering = apps.get_model("marketplace", "Offering")
        if Offering.objects.filter(customer=customer, name=data["name"]).exists():
            raise rf_exceptions.ValidationError(
                {
                    "name": [
                        _("The organization has an offering with this name already.")
                    ]
                }
            )

        dry_run = data["dry_run"]
        # The rules check the offering as it would be created; an error is
        # something the agent cannot work with, so it refuses the create and
        # a dry run reports it.
        findings = consistency.check_document(filled)
        if not dry_run and consistency.has_errors(findings):
            raise rf_exceptions.ValidationError(
                {
                    "findings": OfferingConfigurationFindingSerializer(
                        findings, many=True
                    ).data
                }
            )
        offering_uuid = None
        # A dry run's rows are rolled back, but not what is sent on as they
        # are written, such as event log records: it sends nothing.
        side_effects = skip_side_effects() if dry_run else contextlib.nullcontext()
        try:
            with side_effects, transaction.atomic():
                offering, _created, _sections, warnings = (
                    self._importer()._import_document(
                        filled,
                        {"customer": customer, "category": data["category"]},
                        request.user,
                    )
                )
                offering.template = template
                offering.template_version = template.version
                offering.template_parameters = values
                offering.save(
                    update_fields=[
                        "template",
                        "template_version",
                        "template_parameters",
                    ]
                )
                offering_uuid = offering.uuid
                if dry_run:
                    raise _DryRunRollback
        except _DryRunRollback:
            offering_uuid = None

        # The agent configuration is shown as an export shows it: to who may
        # see the organization's integration settings.
        document = filled
        if not marketplace_permissions.can_see_secret_options(
            request, Offering(customer=customer)
        ):
            document = {
                key: value
                for key, value in filled.items()
                if key != "agent_configuration"
            }

        return response.Response(
            serializers.OfferingTemplateCreateOfferingResponseSerializer(
                {
                    "dry_run": dry_run,
                    "offering_uuid": offering_uuid,
                    "offering_name": data["name"],
                    "template_version": template.version,
                    "parameters": values,
                    "document": document,
                    "warnings": warnings,
                    "findings": findings,
                }
            ).data,
            status=status.HTTP_200_OK if dry_run else status.HTTP_201_CREATED,
        )

    create_offering_serializer_class = (
        serializers.OfferingTemplateCreateOfferingSerializer
    )
    access_declarations = {
        "create_offering": [
            access.custom(
                "Who sees the template, holding "
                f"{PermissionEnum.CREATE_OFFERING.value} on the organization "
                "named in the request: as import_offering."
            )
        ]
    }


# What an offering is compared with its template on: what a template holds.
TEMPLATE_DIFF_EXPORT = {
    # A template fills it from a parameter; an export leaves it out.
    "include_backend_id": True,
    "include_secret_options": False,
    "include_screenshots": False,
    "include_files": False,
    "include_organization_groups": False,
}


def _filled_with(document: dict, values: dict) -> dict:
    """A template document filled in with an offering's recorded parameter
    values; a parameter the offering has no value for takes its default."""
    parameters = document.get(offering_templates.PARAMETERS_KEY) or []
    return offering_templates.fill_document(
        document,
        {
            parameter["key"]: values.get(parameter["key"], parameter.get("default"))
            for parameter in parameters
        },
    )


class ProviderOfferingTemplatesMixin:
    """Offering templates saved from, and compared with, a provider offering.

    Its actions are served under /api/marketplace-provider-offerings/: the
    composition root, waldur_mastermind.marketplace.provider_offerings, mixes
    it into ProviderOfferingViewSet, so the offering is looked up, and its
    visibility applied, as for every other action there.
    """

    @extend_schema(
        summary="Save the offering as an offering template",
        description=(
            "Save the offering's setup -- options, plugin options, agent "
            "configuration, components, plans, endpoints and terms of service "
            "-- as a new, unpublished offering template. Secrets, organization "
            "groups, screenshots and files are left out. The values that tie "
            "the offering to its site (its backend ID, access and endpoint "
            "URLs, the cluster name, account prefixes and service URLs in the "
            "agent configuration) are removed and declared as required "
            "parameters. Staff only."
        ),
        request=serializers.OfferingSaveAsTemplateSerializer,
        responses={201: serializers.OfferingTemplateSerializer},
    )
    @action(detail=True, methods=["post"])
    def save_as_template(self, request, uuid=None):
        offering: marketplace_models.Offering = self.get_object()
        params = serializers.OfferingSaveAsTemplateSerializer(data=request.data)
        params.is_valid(raise_exception=True)
        offering_type = normalize_offering_type(offering.type)
        if offering_type not in offering_templates.OFFERING_TYPES:
            raise rf_exceptions.ValidationError(
                _("Offering templates support these offering types: %s.")
                % ", ".join(offering_templates.OFFERING_TYPES)
            )
        export_data = self._build_offering_export_data(
            offering,
            {
                "include_secret_options": False,
                "include_screenshots": False,
                "include_files": False,
                "include_organization_groups": False,
            },
        )
        template = serializers.OfferingTemplateSerializer(
            data={
                "name": params.validated_data.get("name") or offering.name,
                "description": params.validated_data.get(
                    "description", offering.description
                ),
                "offering_type": offering_type,
                "document": offering_templates.template_document(export_data),
            },
            context=self.get_serializer_context(),
        )
        template.is_valid(raise_exception=True)
        offering_templates.save_unique(lambda: template.save(created_by=request.user))
        return response.Response(template.data, status=status.HTTP_201_CREATED)

    save_as_template_permissions = [structure_permissions.is_staff]

    save_as_template_serializer_class = serializers.OfferingSaveAsTemplateSerializer

    @extend_schema(
        summary="Compare the offering with its offering template",
        description=(
            "Where the offering differs from the offering template it was "
            "created from: from the version it was created from, and from the "
            "template's latest version, both filled in with the parameter "
            "values the offering was created with (a parameter added since "
            "takes its default). The latest version is left out, as null, for "
            "who may not see the template: it is unpublished. Only what the "
            "template sets is compared, "
            "and the offering's name is not. The agent configuration is "
            "compared only for who may see the integration settings. Refused "
            "for an offering not created from a template, or whose template "
            "was deleted."
        ),
        responses={200: serializers.OfferingTemplateDiffSerializer},
    )
    @action(detail=True, methods=["get"])
    def template_diff(self, request, uuid=None):
        offering: marketplace_models.Offering = self.get_object()
        template = offering.template
        created_version = (
            template.versions.filter(number=offering.template_version).first()
            if template is not None
            else None
        )
        if created_version is None:
            raise rf_exceptions.ValidationError(
                _(
                    "The offering was not created from an offering template, or "
                    "its template was deleted."
                )
            )
        actual = self._build_offering_export_data(offering, TEMPLATE_DIFF_EXPORT)
        values = offering.template_parameters or {}
        # Who may not see the template now sees no comparison with it.
        latest_visible = template.is_published or has_staff_access(request)
        return response.Response(
            serializers.OfferingTemplateDiffSerializer(
                {
                    "template_uuid": template.uuid,
                    "template_name": template.name,
                    "template_version": created_version.number,
                    "latest_version": template.version if latest_visible else None,
                    "created_version_differences": offering_templates.document_diff(
                        _filled_with(created_version.document, values), actual
                    ),
                    "latest_version_differences": (
                        offering_templates.document_diff(
                            _filled_with(template.document, values), actual
                        )
                        if latest_visible
                        else None
                    ),
                }
            ).data
        )

    template_diff_permissions = [
        permission_factory(
            PermissionEnum.UPDATE_OFFERING,
            ["*", "customer", "customer.serviceprovider"],
        )
    ]
