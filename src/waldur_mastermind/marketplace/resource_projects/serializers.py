import logging

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from django_fsm import TransitionNotAllowed
from drf_spectacular.utils import extend_schema_field
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers

from waldur_core.permissions import models as permission_models
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.shared.fields import LazyModelSlugRelatedField

from . import models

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

    def validate(self, attrs):
        # Resolve the resource: provided on create, taken from the instance on update.
        resource = attrs.get("resource") or (
            self.instance.resource if self.instance else None
        )
        if resource is None:
            return attrs
        offering = resource.offering
        plugin_options = offering.plugin_options or {}
        if not plugin_options.get("enable_resource_projects"):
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
        if plugin_options.get("resource_projects_limits_required") and (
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

        policy = plugin_options.get("resource_projects_limit_policy", "none")
        if policy not in ("none", "per_project", "aggregate"):
            raise ValidationError(
                {
                    "limits": (
                        f"Unknown resource_projects_limit_policy: '{policy}'. "
                        "Allowed values: 'none', 'per_project', 'aggregate'."
                    )
                }
            )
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
        plugin_options = instance.resource.offering.plugin_options or {}
        if plugin_options.get("auto_ok_resource_projects"):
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


class MemberSyncFieldsMixin(serializers.Serializer):
    """Adds agent-reported sync fields to a UserRole-shaped serializer.

    The fields are emitted only when the view put a ``member_sync_index``
    into the context (i.e. the offering opted in via
    ``enable_membership_sync_status`` and the view prefetched the rows).
    Otherwise they are dropped from the payload entirely, so opted-out
    offerings keep today's exact response shape. An index hit of None
    serializes as null — "the agent has not reported on this grant",
    which is distinct from any real state.
    """

    sync_state = serializers.SerializerMethodField()
    sync_message = serializers.SerializerMethodField()
    sync_reported_at = serializers.SerializerMethodField()

    def _sync_row(self, user_role):
        index = self.context.get("member_sync_index")
        if index is None:
            return None
        scope = user_role.scope
        if isinstance(scope, models.ResourceProject):
            key = (user_role.user_id, "resource_project", scope.id, user_role.role.name)
        else:
            key = (user_role.user_id, "resource", None, user_role.role.name)
        return index.get(key)

    def get_sync_state(self, user_role) -> str | None:
        row = self._sync_row(user_role)
        return row and row.state

    def get_sync_message(self, user_role) -> str | None:
        row = self._sync_row(user_role)
        return row and row.message

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_sync_reported_at(self, user_role):
        row = self._sync_row(user_role)
        if row is None:
            return None
        # A report leaves unchanged rows untouched, so when the agent last
        # reported lives on the resource. Rows stored before that record
        # existed fall back to their own timestamp.
        return self.context.get("member_sync_reported_at") or row.modified

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.context.get("member_sync_index") is None:
            for field in ("sync_state", "sync_message", "sync_reported_at"):
                data.pop(field, None)
        return data


class NestedResourceProjectPermissionSerializer(
    MemberSyncFieldsMixin, serializers.ModelSerializer
):
    """Mirrors NestedProjectPermissionSerializer from waldur_core.structure
    but for ResourceProject scope. Used inside ResourceTeamMemberSerializer
    to expose a user's per-resource_project role grants under one Resource."""

    url = serializers.HyperlinkedRelatedField(
        source="scope",
        lookup_field="uuid",
        view_name="marketplace-resource-project-detail",
        read_only=True,
    )
    uuid = serializers.CharField(read_only=True, source="scope.uuid")
    name = serializers.CharField(read_only=True, source="scope.name")
    role_name = serializers.CharField(read_only=True, source="role.name")
    role_uuid = serializers.UUIDField(read_only=True, source="role.uuid")

    class Meta:
        model = permission_models.UserRole
        fields = [
            "url",
            "uuid",
            "name",
            "role_name",
            "role_uuid",
            "expiration_time",
            "sync_state",
            "sync_message",
            "sync_reported_at",
        ]


class NestedResourceRolePermissionSerializer(
    MemberSyncFieldsMixin, serializers.ModelSerializer
):
    """A single resource-scope role grant. Used inside
    ResourceTeamMemberSerializer.roles so users holding several
    resource-scope roles expose all of them, not just one."""

    role_name = serializers.CharField(read_only=True, source="role.name")
    role_uuid = serializers.UUIDField(read_only=True, source="role.uuid")

    class Meta:
        model = permission_models.UserRole
        fields = [
            "role_name",
            "role_uuid",
            "expiration_time",
            "sync_state",
            "sync_message",
            "sync_reported_at",
        ]


class MemberSyncStatusEntrySerializer(serializers.Serializer):
    """One reported grant in a set_membership_sync_statuses payload."""

    username = serializers.CharField(required=False, allow_blank=True)
    user_uuid = serializers.UUIDField(required=False)
    scope_type = serializers.ChoiceField(
        choices=models.ResourceMemberSyncStatus.ScopeTypes.CHOICES
    )
    resource_project_uuid = serializers.UUIDField(required=False)
    # Bounded by the column: a longer name used to reach the INSERT and fail
    # there with a DataError (HTTP 500) instead of a 400.
    role_name = serializers.CharField(
        max_length=models.ResourceMemberSyncStatus._meta.get_field(
            "role_name"
        ).max_length
    )
    state = serializers.ChoiceField(
        choices=models.ResourceMemberSyncStatus.States.CHOICES
    )
    message = serializers.CharField(required=False, allow_blank=True, default="")

    def validate(self, attrs):
        if not attrs.get("username") and not attrs.get("user_uuid"):
            raise rf_exceptions.ValidationError(
                "Either username or user_uuid is required."
            )
        if (
            attrs["scope_type"]
            == models.ResourceMemberSyncStatus.ScopeTypes.RESOURCE_PROJECT
            and not attrs.get("resource_project_uuid")
        ):
            raise rf_exceptions.ValidationError(
                "resource_project_uuid is required for resource_project scope."
            )
        return attrs


class MemberSyncStatusReportSerializer(serializers.Serializer):
    """Full-replace report of a resource's member sync statuses."""

    statuses = MemberSyncStatusEntrySerializer(many=True)


class MemberSyncStatusReportResultSerializer(serializers.Serializer):
    """Result of a sync-status report: how many rows landed, what was skipped."""

    stored = serializers.IntegerField()
    skipped = serializers.ListField(child=serializers.CharField())
