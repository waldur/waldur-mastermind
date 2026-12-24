from typing import cast

from django.db.models import CharField
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from waldur_core.core import yaml_utils
from waldur_core.core.permissions import has_staff_access
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import normalize_offering_type
from waldur_mastermind.marketplace.shared.fields import LazyModelSlugRelatedField
from waldur_mastermind.marketplace.site_agent import (
    agent_configuration as site_agent_configuration,
)
from waldur_mastermind.marketplace.site_agent import consistency
from waldur_mastermind.marketplace.site_agent.serializers import (
    OfferingConfigurationFindingSerializer,
)

from . import models
from .engine import (
    DOCUMENT_MAX_BYTES,
    DOCUMENT_NAME,
    PARAMETER_TYPES,
    PARAMETERS_KEY,
    check_document,
    names,
    public_document,
)


class OfferingTemplateParameterSerializer(serializers.Serializer):
    key = serializers.CharField()
    # A field named like an attribute of the base class.
    label = serializers.CharField()  # ty: ignore[invalid-assignment]
    description = serializers.CharField(allow_blank=True)
    type = serializers.ChoiceField(choices=list(PARAMETER_TYPES))
    # A field named like an attribute of the base class.
    required = serializers.BooleanField()  # ty: ignore[invalid-assignment]
    default = serializers.JSONField(allow_null=True)
    paths = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Dotted paths into the document that the value fills, such as "
            "offering.backend_id; digits address list items."
        ),
    )
    choices = serializers.ListField(
        child=serializers.JSONField(),
        required=False,
        help_text="The values allowed, when the parameter is limited to some.",
    )
    pattern = serializers.CharField(
        required=False,
        help_text="A regular expression a string value must match in full.",
    )


class OfferingTemplateAgentRolesSerializer(serializers.Serializer):
    """The role backends of a site-agent offering created from a template.

    The names are checked as the offering's agent configuration is: against
    the plugin catalogue, or custom_backends for a plugin of the site's own.
    """

    order_processing_backend = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    membership_sync_backend = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    reporting_backend = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    username_management_backend = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    custom_backends = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        help_text=(
            "Backends of the site's own, not in the plugin catalog, that "
            "the roles may name. Added to the template's."
        ),
    )

    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = sorted(set(data) - set(self.fields))
            if unknown:
                raise serializers.ValidationError(
                    {key: [_("Not a role of the site agent.")] for key in unknown}
                )
        return super().to_internal_value(data)


class OfferingTemplateSerializer(serializers.ModelSerializer):
    """An offering template; non-staff see a published one's public part only."""

    document = serializers.JSONField(
        help_text=(
            "Offering document in the export_offering format, as a mapping or a "
            "YAML string, with agent_configuration and parameters. It may not "
            "hold secret_options, organization groups, screenshots, files, a "
            "customer, resources or people. Non-staff see only the offering's "
            "name, description and type, its components, plans and parameters."
        ),
    )
    parameters = serializers.SerializerMethodField()
    agent_roles = serializers.SerializerMethodField(
        help_text=(
            "The site agent's role backends and custom backends the document "
            "names: what an offering created from the template starts with. "
            "Shown to everyone who sees the template, unlike the rest of its "
            "agent configuration."
        )
    )
    configuration_findings = serializers.SerializerMethodField(
        help_text=(
            "What the site-agent consistency rules find in the document. Paths "
            "a parameter fills are skipped. Staff only."
        )
    )
    created_by = serializers.SlugRelatedField(
        slug_field="uuid", read_only=True, allow_null=True
    )

    class Meta:
        model = models.OfferingTemplate
        fields = (
            "uuid",
            "url",
            "name",
            "description",
            "offering_type",
            "document",
            "parameters",
            "agent_roles",
            "configuration_findings",
            "schema_version",
            "version",
            "is_published",
            "created_by",
            "created",
            "modified",
        )
        read_only_fields = (
            "uuid",
            "url",
            "schema_version",
            "version",
            "created",
            "modified",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-offering-template-detail",
            },
            "offering_type": {
                "help_text": "Offering type the template creates; only Marketplace.SiteAgent for now."
            },
        }

    def get_fields(self):
        fields = super().get_fields()
        if getattr(self.context.get("view"), "swagger_fake_view", False):
            return fields
        request = self.context.get("request")
        if request is None or not has_staff_access(request):
            fields.pop("created_by", None)
            fields.pop("configuration_findings", None)
        return fields

    @extend_schema_field(OfferingTemplateParameterSerializer(many=True))
    def get_parameters(self, template):
        return (template.document or {}).get(PARAMETERS_KEY) or []

    @extend_schema_field(OfferingTemplateAgentRolesSerializer())
    def get_agent_roles(self, template):
        configuration = (template.document or {}).get("agent_configuration") or {}
        return {
            key: configuration[key]
            for key in (*site_agent_configuration.ROLE_FIELDS, "custom_backends")
            if configuration.get(key)
        }

    @extend_schema_field(OfferingConfigurationFindingSerializer(many=True))
    def get_configuration_findings(self, template):
        return consistency.check_document(template.document or {})

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if request is None or not has_staff_access(request):
            data["document"] = public_document(instance.document or {})
        return data

    def validate_document(self, value):
        # Refuses YAML anchors and aliases, which would expand on save.
        return yaml_utils.load_document(
            value,
            DOCUMENT_MAX_BYTES,
            DOCUMENT_NAME,
        )

    def validate(self, attrs):
        offering_type = attrs.get("offering_type") or (
            self.instance.offering_type if self.instance else None
        )
        if offering_type:
            attrs["offering_type"] = normalize_offering_type(offering_type)
        document = attrs.get("document")
        if document is None and "offering_type" in attrs and self.instance:
            document = self.instance.document
        if document is not None:
            try:
                document = check_document(document, attrs.get("offering_type") or "")
            except serializers.ValidationError as e:
                if isinstance(e.detail, dict) and set(e.detail) == {"offering_type"}:
                    raise
                raise serializers.ValidationError({"document": e.detail})
            attrs["document"] = document
            attrs["schema_version"] = document["schema_version"]
        return attrs


class OfferingTemplateVersionSerializer(serializers.ModelSerializer):
    created_by = serializers.SlugRelatedField(
        slug_field="uuid", read_only=True, allow_null=True
    )

    class Meta:
        model = models.OfferingTemplateVersion
        fields = ("number", "document", "document_hash", "created_by", "created")
        read_only_fields = fields


class OfferingTemplatePresetSerializer(serializers.Serializer):
    key = serializers.CharField()
    name = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    offering_type = serializers.CharField()
    parameters = OfferingTemplateParameterSerializer(many=True)
    name_taken = serializers.BooleanField(
        help_text=(
            "An offering template already holds the name this preset would be "
            "loaded under: rename or delete it to load the preset."
        )
    )


class LoadOfferingTemplatePresetSerializer(serializers.Serializer):
    presets = serializers.ListField(
        child=serializers.CharField(),
        allow_empty=False,
        help_text="Keys of the presets to load, as the presets action lists them.",
    )
    publish = serializers.BooleanField(
        default=False,
        help_text="Publish the templates created, so offering creators see them.",
    )

    def validate_presets(self, value):
        unknown = sorted(set(value) - set(names()))
        if unknown:
            raise serializers.ValidationError(
                _("Unknown presets: %s.") % ", ".join(unknown)
            )
        return list(dict.fromkeys(value))


class LoadOfferingTemplatePresetResponseSerializer(serializers.Serializer):
    created = serializers.IntegerField()
    created_names = serializers.ListField(child=serializers.CharField())


class OfferingTemplateCreateOfferingSerializer(serializers.Serializer):
    customer = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Customer.objects.all(),
        help_text="The organization the offering is created for.",
    )
    category = LazyModelSlugRelatedField(
        app_label="marketplace",
        model_name="Category",
        slug_field="uuid",
        help_text="The category the offering is listed in.",
    )
    name = serializers.CharField(
        max_length=cast(
            CharField, catalog_models.Offering._meta.get_field("name")
        ).max_length,
        help_text="Name of the new offering.",
    )
    parameters = serializers.DictField(
        required=False,
        default=dict,
        help_text=(
            "A value for each of the template's parameters, by key. A "
            "parameter left out takes its default."
        ),
    )
    agent_roles = OfferingTemplateAgentRolesSerializer(
        required=False,
        help_text=(
            "Backends for the site agent's roles, replacing the template's. A "
            "role left out keeps the template's backend; a blank one names "
            "none."
        ),
    )
    backend_settings = serializers.DictField(
        required=False,
        help_text=(
            "Backend settings of the site agent, by name, over the template's: "
            "what the chosen role backends need that the template does not "
            "set. A nested mapping is merged key by key. Checked as the "
            "agent configuration's backend_settings; secrets are refused, "
            "they stay in the agent configuration file on the agent host. "
            "Site agent templates only."
        ),
    )
    dry_run = serializers.BooleanField(
        default=False,
        help_text=(
            "Check everything and report what would be created, creating nothing."
        ),
    )

    def validate_backend_settings(self, value):
        # The message names the setting, never its value.
        secrets = site_agent_configuration.find_secret_settings(value)
        if secrets:
            raise serializers.ValidationError(
                {
                    path: [
                        _(
                            "This is a secret, or is named like one. Keep it in "
                            "the agent configuration file on the agent host; "
                            "Waldur does not store it."
                        )
                    ]
                    for path in secrets
                }
            )
        return value


class OfferingTemplateCreateOfferingResponseSerializer(serializers.Serializer):
    dry_run = serializers.BooleanField()
    offering_uuid = serializers.UUIDField(
        allow_null=True, help_text="The new offering; null on a dry run."
    )
    offering_name = serializers.CharField()
    template_version = serializers.IntegerField()
    parameters = serializers.DictField(
        help_text="The value of every parameter, defaults included."
    )
    document = serializers.JSONField(
        help_text=(
            "The template's document with the parameters filled in: what the "
            "offering is created from, in the import_offering format. Its "
            "agent_configuration is left out for who may not see the "
            "organization's integration settings."
        )
    )
    warnings = serializers.ListField(
        child=serializers.CharField(),
        help_text="What the import of the document reported.",
    )
    findings = OfferingConfigurationFindingSerializer(
        many=True,
        help_text=(
            "What the site-agent consistency rules find in the filled-in "
            "document, errors first. A create with an error is refused."
        ),
    )


class OfferingTemplateDifferenceSerializer(serializers.Serializer):
    path = serializers.CharField(
        help_text=(
            "Where the offering differs, such as components[cpu].unit_factor: "
            "list items are named by their type, name or version."
        )
    )
    template = serializers.JSONField(
        allow_null=True, help_text="What the template sets; null when it has none."
    )
    offering = serializers.JSONField(
        allow_null=True, help_text="What the offering has; null when it has none."
    )


class OfferingTemplateDiffSerializer(serializers.Serializer):
    template_uuid = serializers.UUIDField()
    template_name = serializers.CharField()
    template_version = serializers.IntegerField(
        help_text="The version the offering was created from."
    )
    latest_version = serializers.IntegerField(
        allow_null=True,
        help_text="The template's latest version; null for who may not see the "
        "template, as it is unpublished.",
    )
    created_version_differences = OfferingTemplateDifferenceSerializer(
        many=True,
        help_text="Differences from the version the offering was created from.",
    )
    latest_version_differences = OfferingTemplateDifferenceSerializer(
        many=True,
        allow_null=True,
        help_text="Differences from the latest version; null with latest_version.",
    )


class OfferingSaveAsTemplateSerializer(serializers.Serializer):
    name = serializers.CharField(
        max_length=cast(
            CharField, models.OfferingTemplate._meta.get_field("name")
        ).max_length,
        required=False,
        allow_blank=False,
        help_text="Name of the template. Defaults to the offering's name.",
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Description of the template. Defaults to the offering's.",
    )
