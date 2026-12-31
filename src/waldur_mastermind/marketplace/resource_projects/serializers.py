import logging

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from django_fsm import TransitionNotAllowed
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers

from waldur_core.core.typed_options import serializer_from_options
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.pat_filtering import PATScopeListFilter
from waldur_core.permissions.utils import has_permission
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.shared.fields import LazyModelSlugRelatedField

from . import models, services
from .options import ResourceProjectsPluginOptions

logger = logging.getLogger(__name__)


class ResourceProjectSerializer(serializers.ModelSerializer):
    resource = LazyModelSlugRelatedField(
        app_label="marketplace",
        model_name="Resource",
        slug_field="uuid",
    )
    resource_uuid = serializers.UUIDField(read_only=True, source="resource.uuid")
    resource_name = serializers.ReadOnlyField(source="resource.name")
    state = serializers.CharField(source="get_state_display", read_only=True)
    # default=None is required: without it DRF raises SkipField when
    # removed_by is NULL and drops the key from the payload entirely, while
    # the OpenAPI schema still declares it required — generated SDK clients
    # then crash with KeyError on every project that has not been removed.
    # allow_null keeps the declared type in sync with that null value.
    removed_by_username = serializers.CharField(
        source="removed_by.username", read_only=True, allow_null=True, default=None
    )
    created_by_username = serializers.CharField(
        source="created_by.username", read_only=True, allow_null=True, default=None
    )
    # The model field is nullable; without allow_null the OpenAPI schema
    # declares it non-nullable and generated SDK clients call from_dict(None).
    termination_metadata = serializers.JSONField(read_only=True, allow_null=True)

    class Meta:
        model = models.ResourceProject
        fields = (
            "uuid",
            "resource",
            "name",
            "description",
            "backend_id",
            "state",
            "error_message",
            "limits",
            "current_usages",
            "resource_uuid",
            "resource_name",
            "created",
            "modified",
            "is_removed",
            "removed_date",
            "removed_by",
            "removed_by_username",
            "created_by_username",
            "termination_metadata",
        )
        read_only_fields = (
            "uuid",
            "backend_id",
            "state",
            "error_message",
            "current_usages",
            "created",
            "modified",
            "is_removed",
            "removed_date",
            "removed_by",
            "removed_by_username",
            "created_by_username",
            "termination_metadata",
        )
        # Disable DRF auto-validators. The model has a partial UniqueConstraint
        # (Q(is_removed=False)) that DRF tries to validate with is_removed read
        # from attrs, but is_removed is read-only here so the auto-validator
        # crashes with KeyError on PATCH. We re-implement the check explicitly
        # below in validate() so create/update still get a clean 400.
        validators: list = []

    def validate_resource(self, resource):
        # The permission checks of an update look at the resource the project
        # belongs to, not at another one the request may name.
        if self.instance is not None and resource != self.instance.resource:
            self._check_resource_is_visible(resource)
            raise serializers.ValidationError(
                _("A resource project cannot be moved to another resource.")
            )
        # Before the limits are compared with those of the resource: a refusal
        # tells what they are. Declared in the viewset's access_declarations;
        # change the two together.
        if self.instance is None:
            request = self.context["request"]
            if not any(
                has_permission(request, PermissionEnum.UPDATE_RESOURCE, scope)
                for scope in (resource.project, resource.project.customer)
            ):
                self._check_resource_is_visible(resource)
                raise rf_exceptions.PermissionDenied()
        return resource

    def _check_resource_is_visible(self, resource):
        request = self.context["request"]
        visible = type(resource).objects.all().filter_for_user(request.user)
        # A personal access token reaches only the resources its bindings do.
        visible = PATScopeListFilter().filter_queryset(
            request, visible, self.context.get("view")
        )
        if not visible.filter(pk=resource.pk).exists():
            # As for a resource that is not there, down to the way the request
            # spells the UUID.
            self.fields["resource"].fail(
                "does_not_exist",
                slug_name="uuid",
                value=self.initial_data["resource"],
            )

    @staticmethod
    def _get_limit_policy(offering) -> str:
        # Read the stored value rather than ResourceProjectsPluginOptions, which
        # turns an unknown policy into None: that one must be refused, not
        # treated as "none".
        policy = (offering.plugin_options or {}).get("resource_projects_limit_policy")
        if policy in (None, ""):
            # Never set, or cleared by the provider.
            return "none"
        if policy not in ("none", "per_project", "aggregate"):
            raise ValidationError(
                {
                    "limits": (
                        f"Unknown resource_projects_limit_policy: '{policy}'. "
                        "Allowed values: 'none', 'per_project', 'aggregate'."
                    )
                }
            )
        return policy

    def validate(self, attrs):
        # Resolve the resource: provided on create, taken from the instance on update.
        resource = attrs.get("resource") or (
            self.instance.resource if self.instance else None
        )
        if resource is None:
            return attrs
        offering = resource.offering
        rp_options = ResourceProjectsPluginOptions.of(offering)
        if not rp_options.enable_resource_projects:
            raise ValidationError(
                "Resource projects are not enabled for this offering."
            )

        # Active-name uniqueness: the model has a partial UniqueConstraint
        # over is_removed=False, but DRF's auto-validator can't be used
        # (see Meta.validators above), so check explicitly here.
        name = attrs.get("name")
        if name:
            sibling_qs = models.ResourceProject.available_objects.filter(
                resource=resource, name=name
            )
            if self.instance is not None:
                sibling_qs = sibling_qs.exclude(pk=self.instance.pk)
            if sibling_qs.exists():
                raise rf_exceptions.ValidationError(
                    {
                        "name": _(
                            "A resource project with this name already exists "
                            "on this resource."
                        )
                    }
                )

        # When the offering requires limits, every limit-billing component
        # must have a value. Enforced on create, and on update only when
        # the user actually touches `limits` (otherwise a partial update
        # that doesn't change limits would spuriously trip this check).
        # Use case: backends that reject projects without quotas, e.g. the
        # rancher-keycloak-operator's project-level resourceQuota.limit.
        is_create = self.instance is None
        if rp_options.resource_projects_limits_required and (
            is_create or "limits" in attrs
        ):
            # Mirror utils.get_components_map: any component that's
            # sub-allocatable to a project is also required when this
            # flag is on. That's LIMIT-billed plus prepaid ONE_TIME
            # (e.g. helpdesk-style up-front allocations).
            required_types = sorted(offering.get_limit_components(resource.plan))
            provided = attrs.get("limits") or {}
            missing = [t for t in required_types if not provided.get(t)]
            if missing:
                raise rf_exceptions.ValidationError(
                    {
                        "limits": (
                            "This offering requires limits for all "
                            f"components. Missing or empty: {missing}."
                        )
                    }
                )

        # Limits validation. On partial updates `limits` may be omitted —
        # in that case we skip enforcement (no change requested).
        limits = attrs.get("limits")
        if limits is None:
            return attrs

        # Per-component bounds (offering component min/max) apply regardless
        # of the policy: an operator's component caps are always honoured.
        for component, value in catalog_limits.get_components_map(
            limits, offering, resource.plan
        ):
            catalog_limits.validate_min_max_limit(value, component)

        policy = self._get_limit_policy(offering)
        if policy == "none":
            return attrs

        resource_limits = resource.limits or {}

        if policy == "per_project":
            errors = {}
            for key, value in limits.items():
                cap = resource_limits.get(key)
                if cap is not None and value > cap:
                    errors[key] = (
                        f"Project limit {value} exceeds the parent resource limit {cap}."
                    )
            if errors:
                raise rf_exceptions.ValidationError({"limits": errors})

        elif policy == "aggregate":
            sibling_qs = models.ResourceProject.available_objects.filter(
                resource=resource
            )
            if self.instance is not None:
                sibling_qs = sibling_qs.exclude(pk=self.instance.pk)
            sibling_totals: dict[str, int] = {}
            for sibling in sibling_qs.only("limits"):
                for key, value in (sibling.limits or {}).items():
                    sibling_totals[key] = sibling_totals.get(key, 0) + value
            errors = {}
            for key, value in limits.items():
                cap = resource_limits.get(key)
                if cap is None:
                    continue
                projected_total = sibling_totals.get(key, 0) + value
                if projected_total > cap:
                    errors[key] = (
                        f"Aggregate project limits ({projected_total}) would exceed "
                        f"the parent resource limit ({cap})."
                    )
            if errors:
                raise rf_exceptions.ValidationError({"limits": errors})

        return attrs

    def create(self, validated_data):
        instance = super().create(validated_data)
        if ResourceProjectsPluginOptions.of(
            instance.resource.offering
        ).auto_ok_resource_projects:
            try:
                instance.set_state_ok()
                instance.save(update_fields=["state"])
            except TransitionNotAllowed:
                # Defensive: a fresh CREATING row should always be eligible.
                logger.warning(
                    "auto_ok_resource_projects is enabled but transition to OK "
                    "failed for ResourceProject %s (state=%s).",
                    instance.uuid,
                    instance.get_state_display(),
                )
        return instance

    def update(self, instance, validated_data):
        return services.update_resource_project(
            resource_project=instance, changes=validated_data
        )


class ResourceProjectBackendIdSerializer(serializers.Serializer):
    backend_id = serializers.CharField()


class ResourceProjectRecoverySerializer(serializers.Serializer):
    restore_team_members = serializers.BooleanField(
        default=False,
        help_text=_(
            "Recreate the UserRole rows captured at soft-delete time. "
            "Requires termination_metadata to be present (set on soft-deletes "
            "performed after the recovery feature shipped)."
        ),
    )
    send_invitations_to_previous_members = serializers.BooleanField(
        default=False,
        help_text=_(
            "Send invitations to users who had access before soft-delete. "
            "Mutually exclusive with restore_team_members."
        ),
    )

    def validate(self, attrs):
        if attrs.get("restore_team_members") and attrs.get(
            "send_invitations_to_previous_members"
        ):
            raise serializers.ValidationError(
                "restore_team_members and send_invitations_to_previous_members "
                "are mutually exclusive."
            )
        return attrs


class ResourceProjectErrorMessageSerializer(serializers.Serializer):
    """Body for ``ResourceProjectViewSet.set_state_erred``.

    Mirrors how site agents (e.g. waldur-site-agent's rancher-kc-crd
    plugin) report a downstream-operator failure back to Waldur. The
    field is optional so callers that just want to flip the FSM
    without an explanation can post an empty body.
    """

    error_message = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="Free-form description of why the project transitioned to Erred.",
    )


ResourceProjectsPluginOptionsSerializer = serializer_from_options(
    ResourceProjectsPluginOptions,
    "ResourceProjectsPluginOptionsSerializer",
    module=__name__,
)
