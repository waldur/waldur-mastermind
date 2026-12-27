from typing import TYPE_CHECKING, cast

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError

from waldur_core.core import access
from waldur_core.core import hooks as core_hooks
from waldur_core.core.enums import FindingSeverities
from waldur_core.core.models import User
from waldur_core.core.serializers import (
    RestrictedSerializerMixin,
    TranslatedModelSerializerMixin,
    get_localized_field_names,
)
from waldur_core.core.utils import is_uuid_like
from waldur_core.permissions.enums import (
    CREATE_PERMISSIONS,
    DELETE_PERMISSIONS,
    GLOBAL_DENIED_PERMISSIONS,
    TYPE_KEYS,
    TYPE_MAP,
    UPDATE_PERMISSIONS,
    PermissionEnum,
)
from waldur_core.permissions.utils import (
    RoleChange,
    build_org_role_name,
    ensure_unique_role_name,
    get_create_permission,
    get_delete_permission,
    get_global_role_scope,
    get_scope_customer,
    get_update_permission,
    has_permission,
    has_scope_team_permission,
    validate_role_change,
    validate_role_grant,
)

from . import models


def _require_customer_model():
    customer_model = core_hooks.get_customer_model()
    if customer_model is None:
        raise ValidationError("Organization support is not available.")
    return customer_model


class CustomerSlugRelatedField(serializers.SlugRelatedField):
    """SlugRelatedField resolving ``Customer`` lazily through ``core_hooks``."""

    def get_queryset(self):
        customer_model = core_hooks.get_customer_model()
        if customer_model is None:
            return None
        return customer_model.objects.all()

    @property
    def queryset(self):
        return self.get_queryset()

    @queryset.setter
    def queryset(self, value):
        pass

    def to_internal_value(self, data):
        if self.get_queryset() is None:
            raise ValidationError("Organization support is not available.")
        return super().to_internal_value(data)


class RoleDetailsSerializer(RestrictedSerializerMixin, TranslatedModelSerializerMixin):
    class Meta:
        model = models.Role
        fields = (
            "uuid",
            "name",
            "description",
            "permissions",
            "is_system_role",
            "is_active",
            "users_count",
            "content_type",
            "template_uuid",
            "template_name",
            "customer_uuid",
            "customer_name",
        )
        extra_kwargs = {"is_system_role": {"read_only": True}}

    permissions = serializers.SerializerMethodField()
    users_count = serializers.SerializerMethodField()
    content_type = serializers.SerializerMethodField()
    template_uuid = serializers.SerializerMethodField()
    template_name = serializers.CharField(
        source="template.name", read_only=True, allow_null=True
    )
    customer_uuid = serializers.SerializerMethodField()
    customer_name = serializers.SerializerMethodField()

    def get_template_uuid(self, role: models.Role) -> str | None:
        return role.template.uuid.hex if role.template_id else None

    def _owning_customers(self) -> dict:
        # role_id -> owning Customer, for org-scoped clones. Built once per
        # serializer instance (two queries total) so listing roles stays free of
        # an N+1, since the app bootstraps ENV.roles from this endpoint.
        if hasattr(self, "_owning_customers_map"):
            return self._owning_customers_map
        customer_model = core_hooks.get_customer_model()
        if customer_model is None:
            self._owning_customers_map = {}
            return self._owning_customers_map
        customer_ct = ContentType.objects.get_for_model(customer_model)
        availabilities = list(
            models.RoleAvailability.objects.filter(
                content_type=customer_ct
            ).values_list("role_id", "object_id")
        )
        customers_by_id = customer_model.objects.in_bulk(
            {object_id for _, object_id in availabilities}
        )
        self._owning_customers_map = {
            role_id: customers_by_id[object_id]
            for role_id, object_id in availabilities
            if object_id in customers_by_id
        }
        return self._owning_customers_map

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_customer_uuid(self, role: models.Role) -> str | None:
        customer = self._owning_customers().get(role.id)
        return customer.uuid.hex if customer else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_customer_name(self, role: models.Role) -> str | None:
        customer = self._owning_customers().get(role.id)
        return customer.name if customer else None

    def get_permissions(self, role: models.Role) -> list[str]:
        return list(
            models.RolePermission.objects.filter(role=role)
            .order_by("permission")
            .values_list("permission", flat=True)
        )

    # The API schema leaves out that this is null for anyone but staff and support.
    @extend_schema_field(int)
    def get_users_count(self, role: models.Role) -> int | None:
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if not user or user.is_anonymous or not (user.is_staff or user.is_support):
            return None
        return models.UserRole.objects.filter(is_active=True, role=role).count()

    # The API schema leaves out that this is null for a type not in TYPE_MAP.
    @extend_schema_field(TYPE_KEYS)  # ty: ignore[invalid-argument-type]
    def get_content_type(self, role: models.Role) -> TYPE_KEYS | None:
        for external_ct_id, (app_label, model) in TYPE_MAP.items():
            if (
                role.content_type.app_label == app_label
                and role.content_type.model == model
            ):
                return cast(TYPE_KEYS, external_ct_id)
        return None


class RoleModifySerializer(RoleDetailsSerializer):
    permissions = serializers.JSONField()
    content_type = serializers.CharField()

    def validate(self, attrs):
        if not self.instance:
            if models.Role.objects.filter(name=attrs["name"]).exists():
                raise ValidationError("Name should be unique.")
        else:
            if (
                models.Role.objects.filter(name=attrs["name"])
                .exclude(id=self.instance.id)
                .exists()
            ):
                raise ValidationError("Name should be unique.")
        if self.instance and self.instance.is_system_role:
            if attrs.get("name") != self.instance.name:
                raise ValidationError("Changing name for system role is not possible.")
        # An organization-scoped role's name encodes its owning organization
        # (CUSTOMER.<uuid>.SUFFIX) and its scope binds it to that organization, so
        # neither may change — only the description and permissions are editable.
        if self.instance and self._is_org_scoped(self.instance):
            if attrs.get("name") != self.instance.name:
                raise ValidationError(
                    "Changing name of an organization role is not possible."
                )
            if attrs.get("content_type") != self.instance.content_type:
                raise ValidationError(
                    "Changing scope of an organization role is not possible."
                )
        content_type = attrs.get("content_type") or getattr(
            self.instance, "content_type", None
        )
        if content_type is not None and content_type.natural_key() == tuple(
            TYPE_MAP["global"]
        ):
            denied = sorted(
                set(attrs.get("permissions") or ()) & GLOBAL_DENIED_PERMISSIONS
            )
            if denied:
                raise ValidationError(
                    {
                        "permissions": [
                            "A site-wide role cannot manage an organization's "
                            "team: " + ", ".join(denied)
                        ]
                    }
                )
        return attrs

    @staticmethod
    def _is_org_scoped(role: models.Role) -> bool:
        # Deliberately an availability EXISTS rather than a lookup of the owning
        # Customer: a scope row is a generic FK and is not cascaded when the
        # organization is hard-deleted, and an orphaned clone must stay guarded.
        app_label, model = TYPE_MAP["customer"]
        return role.availability.filter(
            content_type__app_label=app_label,
            content_type__model=model,
        ).exists()

    def validate_content_type(self, type_name):
        if type_name not in TYPE_MAP:
            raise ValidationError("Invalid content type.")
        return ContentType.objects.get_by_natural_key(*TYPE_MAP[type_name])

    def validate_permissions(self, permissions):
        invalid = set(permissions) - set(perm.value for perm in PermissionEnum)
        if invalid:
            raise ValidationError(f"Invalid permissions {','.join(invalid)}")
        return permissions

    def create(self, validated_data):
        permissions = validated_data.pop("permissions")
        role = super().create(validated_data)
        for permission in permissions:
            models.RolePermission.objects.create(role=role, permission=permission)
        return role

    def update(self, instance, validated_data):
        current_permissions = set(
            models.RolePermission.objects.filter(role=instance).values_list(
                "permission", flat=True
            )
        )
        new_permissions = set(validated_data.pop("permissions"))
        role = super().update(instance, validated_data)
        models.RolePermission.objects.filter(
            role=role, permission__in=current_permissions - new_permissions
        ).delete()

        for permission in new_permissions - current_permissions:
            models.RolePermission.objects.create(role=role, permission=permission)

        return role


class RoleDescriptionSerializer(TranslatedModelSerializerMixin):
    class Meta:
        model = models.Role
        fields = ("description",)


class RoleAvailabilityDetailsSerializer(serializers.ModelSerializer):
    """Read-only flat view of a RoleAvailability row for the staff admin
    panel — joins role, scope and (where applicable) the OfferingProfile
    that injected the row so staff can audit role-to-scope bindings."""

    role_uuid = serializers.UUIDField(read_only=True, source="role.uuid")
    role_name = serializers.CharField(read_only=True, source="role.name")
    role_content_type = serializers.SerializerMethodField()
    scope_type = serializers.SerializerMethodField()
    scope_uuid = serializers.SerializerMethodField()
    scope_name = serializers.SerializerMethodField()
    is_profile_managed = serializers.SerializerMethodField()
    profile_uuid = serializers.SerializerMethodField()
    profile_name = serializers.SerializerMethodField()

    class Meta:
        model = models.RoleAvailability
        fields = (
            "uuid",
            "role_uuid",
            "role_name",
            "role_content_type",
            "scope_type",
            "scope_uuid",
            "scope_name",
            "is_profile_managed",
            "profile_uuid",
            "profile_name",
        )

    def get_role_content_type(self, obj) -> str | None:
        for external, (app_label, model) in TYPE_MAP.items():
            ct = obj.role.content_type
            if ct and ct.app_label == app_label and ct.model == model:
                return external
        return obj.role.content_type.model if obj.role.content_type else None

    def get_scope_type(self, obj) -> str | None:
        for external, (app_label, model) in TYPE_MAP.items():
            ct = obj.content_type
            if ct.app_label == app_label and ct.model == model:
                return external
        return obj.content_type.model

    def get_scope_uuid(self, obj) -> str | None:
        scope = obj.scope
        return scope.uuid.hex if scope and getattr(scope, "uuid", None) else None

    def get_scope_name(self, obj) -> str | None:
        scope = obj.scope
        return getattr(scope, "name", None) if scope else None

    def _bound_profile(self, obj):
        """Return the OfferingProfile that contributed this availability,
        or None for direct (per-offering API) bindings."""
        offering = obj.scope
        if offering is None:
            return None
        profile = getattr(offering, "profile", None)
        if profile is None:
            return None
        if profile.roles.filter(id=obj.role_id).exists():
            return profile
        return None

    def get_is_profile_managed(self, obj) -> bool:
        return self._bound_profile(obj) is not None

    def get_profile_uuid(self, obj) -> str | None:
        profile = self._bound_profile(obj)
        return profile.uuid.hex if profile else None

    def get_profile_name(self, obj) -> str | None:
        profile = self._bound_profile(obj)
        return profile.name if profile else None


def clone_role_for_customer(
    template, customer, description=None, conceal_template=True
):
    """Create an organization-private copy of ``template`` bound to ``customer``.

    The clone keeps ``template``'s content type and permission set (including its
    translated descriptions). Its name is ``{SCOPE}.{customer_slug}.{suffix}`` —
    scope prefix first, so the ``name__startswith="PROJECT."`` filters still see
    project clones, and the organization slug keeps the name human-readable
    (it is re-synced when the slug changes, and a collision suffix guards global
    uniqueness). Availability is bound to the customer so the clone is usable
    only within that organization and its projects.

    When ``conceal_template`` is set, the source system role is also concealed for
    the organization so the clone supersedes it (avoiding two identically-labelled
    entries in the pickers). The freshly-created clone counts as the surviving
    grantable role, so the concealment lockout guard passes.
    """
    if template.content_type.model not in ("customer", "project"):
        raise ValidationError(
            "Only customer and project roles can be cloned into an organization."
        )
    # Access checks resolve clones one level deep (role or role.template), so a
    # chain would silently escape them — and double up the slug in the name.
    if template.template_id is not None:
        raise ValidationError(
            "A clone cannot be cloned. Clone the original role instead."
        )
    customer_ct = ContentType.objects.get_for_model(_require_customer_model())
    already_cloned = models.Role.objects.filter(
        template=template,
        availability__content_type=customer_ct,
        availability__object_id=customer.id,
    ).exists()
    if already_cloned:
        raise ValidationError(
            "This template has already been cloned into this organization."
        )
    new_name = ensure_unique_role_name(build_org_role_name(template, customer.slug))
    with transaction.atomic():
        role = models.Role(
            name=new_name,
            content_type=template.content_type,
            is_system_role=False,
            description=description or template.description,
            template=template,
        )
        # Preserve the template's per-language descriptions (modeltranslation).
        # Skipped when an explicit override is given (it wins for the base field).
        if not description:
            for field in get_localized_field_names("description"):
                setattr(role, field, getattr(template, field))
        try:
            role.save()
        except DjangoValidationError:
            raise ValidationError(
                "This template has already been cloned into this organization."
            )
        for permission in template.permissions.values_list("permission", flat=True):
            role.add_permission(permission)
        models.RoleAvailability.objects.create(
            role=role, content_type=customer_ct, object_id=customer.id
        )
        if conceal_template:
            validate_concealment_allowed(customer, template)
            models.CustomerRoleConcealment.objects.get_or_create(
                role=template, content_type=customer_ct, object_id=customer.id
            )
    return role


class RoleCloneSerializer(serializers.Serializer):
    customer = CustomerSlugRelatedField(slug_field="uuid")
    description = serializers.CharField(required=False, allow_blank=True)
    conceal_template = serializers.BooleanField(default=True)


def validate_concealment_allowed(customer, role):
    """Lockout guard for concealment.

    Refuse to conceal the last grantable role that can add members at the role's
    own scope (e.g. the last customer OWNER-capable role), which would otherwise
    make the organization ungovernable. A role that does not itself carry the
    scope's create-permission is always safe to conceal.
    """
    create_permission = get_create_permission(role.content_type.model_class())
    if create_permission is None:
        return
    if not role.permissions.filter(permission=create_permission.value).exists():
        return
    customer_ct = ContentType.objects.get_for_model(_require_customer_model())
    concealed_ids = set(
        models.CustomerRoleConcealment.objects.filter(
            content_type=customer_ct, object_id=customer.id
        ).values_list("role_id", flat=True)
    )
    concealed_ids.add(role.id)
    candidates = (
        models.Role.objects.filter(
            content_type=role.content_type,
            is_active=True,
            permissions__permission=create_permission.value,
        )
        .exclude(id__in=concealed_ids)
        .distinct()
    )
    for candidate in candidates:
        if not candidate.availability.exists():
            return  # a system (globally available) role remains
        if candidate.availability.filter(
            content_type=customer_ct, object_id=customer.id
        ).exists():
            return  # an org-private role remains
    raise ValidationError(
        "Cannot conceal the last role that can grant access for this organization."
    )


class CustomerRoleConcealmentSerializer(serializers.ModelSerializer):
    role = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.Role.objects.all()
    )
    customer = CustomerSlugRelatedField(
        slug_field="uuid",
        write_only=True,
    )
    role_name = serializers.CharField(read_only=True, source="role.name")
    customer_uuid = serializers.SerializerMethodField()
    customer_name = serializers.SerializerMethodField()

    class Meta:
        model = models.CustomerRoleConcealment
        fields = (
            "uuid",
            "role",
            "role_name",
            "customer",
            "customer_uuid",
            "customer_name",
        )

    def get_customer_uuid(self, obj) -> str | None:
        scope = obj.scope
        return scope.uuid.hex if scope and getattr(scope, "uuid", None) else None

    def get_customer_name(self, obj) -> str | None:
        scope = obj.scope
        return getattr(scope, "name", None) if scope else None

    def validate(self, attrs):
        role = attrs["role"]
        customer = attrs["customer"]
        if role.content_type.model not in ("customer", "project"):
            raise ValidationError(
                "Only customer and project roles can be concealed for an organization."
            )
        # The role must actually be grantable in this organization: a system
        # role (no availability records) or this organization's own clone.
        # Another organization's private clone is not available here and must not
        # be concealable — nor is there anything to conceal.
        if role.availability.exists():
            customer_ct = ContentType.objects.get_for_model(_require_customer_model())
            available_here = role.availability.filter(
                content_type=customer_ct, object_id=customer.id
            ).exists()
            if not available_here:
                raise ValidationError("Role is not available in this organization.")
        validate_concealment_allowed(customer, role)
        return attrs

    def create(self, validated_data):
        role = validated_data["role"]
        customer = validated_data["customer"]
        customer_ct = ContentType.objects.get_for_model(_require_customer_model())
        concealment, _ = models.CustomerRoleConcealment.objects.get_or_create(
            role=role, content_type=customer_ct, object_id=customer.id
        )
        return concealment


class UserRoleDetailsSerializer(serializers.ModelSerializer):
    role_name = serializers.ReadOnlyField(source="role.name")
    role_uuid = serializers.UUIDField(read_only=True, source="role.uuid")
    user_uuid = serializers.UUIDField(read_only=True, source="user.uuid")
    user_email = serializers.ReadOnlyField(source="user.email")
    user_full_name = serializers.ReadOnlyField(source="user.full_name")
    user_username = serializers.ReadOnlyField(source="user.username")
    user_image = serializers.ImageField(source="user.image", read_only=True)
    user_is_service_account = serializers.BooleanField(
        source="user.is_service_account", read_only=True
    )
    created_by_full_name = serializers.ReadOnlyField(source="created_by.full_name")
    created_by_uuid = serializers.UUIDField(read_only=True, source="created_by.uuid")
    # Serializer field name shadows DRF Field attribute.
    source = serializers.CharField(read_only=True)  # ty: ignore[invalid-assignment]
    grant_reason = serializers.CharField(read_only=True)

    class Meta:
        model = models.UserRole
        fields = (
            "uuid",
            "created",
            "expiration_time",
            "role_name",
            "role_uuid",
            "user_email",
            "user_full_name",
            "user_username",
            "user_uuid",
            "user_image",
            "user_is_service_account",
            "created_by_full_name",
            "created_by_uuid",
            "source",
            "grant_reason",
        )


class PermissionSerializer(serializers.ModelSerializer):
    uuid = serializers.UUIDField(read_only=True)
    user_uuid = serializers.UUIDField(read_only=True, source="user.uuid")
    user_name = serializers.CharField(read_only=True, source="user.full_name")
    user_slug = serializers.CharField(read_only=True, source="user.slug")
    user_username = serializers.CharField(read_only=True, source="user.username")
    user_email = serializers.CharField(read_only=True, source="user.email")
    user_is_service_account = serializers.BooleanField(
        read_only=True, source="user.is_service_account"
    )
    created_by_full_name = serializers.CharField(
        read_only=True, source="created_by.full_name"
    )
    created_by_username = serializers.CharField(
        read_only=True, source="created_by.username"
    )
    revoked_by_full_name = serializers.CharField(
        read_only=True, source="revoked_by.full_name", allow_null=True
    )
    revoked_by_username = serializers.CharField(
        read_only=True, source="revoked_by.username", allow_null=True
    )
    role_name = serializers.CharField(read_only=True, source="role.name")
    role_description = serializers.CharField(read_only=True, source="role.description")
    role_uuid = serializers.UUIDField(read_only=True, source="role.uuid")
    scope_type = serializers.SerializerMethodField()
    scope_uuid = serializers.UUIDField(read_only=True, source="scope.uuid")
    scope_name = serializers.CharField(read_only=True, source="scope.name")
    customer_uuid = serializers.SerializerMethodField()
    customer_name = serializers.SerializerMethodField()
    resource_uuid = serializers.SerializerMethodField()
    project_uuid = serializers.SerializerMethodField()
    scope_is_removed = serializers.SerializerMethodField()
    # Provenance of a machine-issued grant; never settable over the API.
    # Serializer field name shadows DRF Field attribute.
    source = serializers.CharField(read_only=True)  # ty: ignore[invalid-assignment]

    class Meta:
        model = models.UserRole
        fields = (
            "uuid",
            "user_uuid",
            "user_name",
            "user_slug",
            "user_username",
            "user_email",
            "user_is_service_account",
            "created",
            "expiration_time",
            "is_active",
            "created_by_full_name",
            "created_by_username",
            "revoked_by_full_name",
            "revoked_by_username",
            "revoke_reason",
            "source",
            "role_name",
            "role_description",
            "role_uuid",
            "scope_type",
            "scope_uuid",
            "scope_name",
            "scope_is_removed",
            "customer_uuid",
            "customer_name",
            "resource_uuid",
            "project_uuid",
        )

    @extend_schema_field(serializers.BooleanField())
    def get_scope_is_removed(self, obj) -> bool:
        """Whether the role's scope has been soft-deleted (e.g. a removed
        project). Used by the frontend to indicate historical memberships on
        deleted scopes and to hide the restore action for them."""
        scope = obj.scope
        if scope is None:
            return False
        return bool(getattr(scope, "is_removed", False))

    def get_scope_type(self, obj) -> str | None:
        if obj.scope is None:
            return None
        model_name = obj.scope._meta.model_name
        for key, (app, model) in TYPE_MAP.items():
            if model == model_name:
                return key
        return model_name

    def _resolve_customer(self, obj):
        """The organisation a role's scope belongs to.

        Most scopes carry ``customer`` themselves, directly or as a property.
        When the scope *is* a customer (e.g. CUSTOMER.OWNER), that organisation
        is the scope itself — there is no nested ``.customer``.

        Proposals deliberately do not expose ``customer``: ``get_scope_ancestors``
        appends ``scope.customer`` when it exists, and ``pat_filtering`` mirrors
        that walk exactly, so giving ``Proposal`` the attribute would hand it an
        ancestor it is documented not to have — a permission-surface change,
        made silently, for the sake of a display column. Resolve it here
        instead, where it only ever reaches the response.

        The chain is the one ``Proposal.Permissions.customer_path`` already
        names: the organisation running the call the proposal was submitted to.
        """
        scope = obj.scope
        if scope is None:
            return None
        model_name = scope._meta.model_name
        if model_name == "customer":
            return scope
        if model_name == "proposal":
            round_ = getattr(scope, "round", None)
            call = getattr(round_, "call", None)
            manager = getattr(call, "manager", None)
            return getattr(manager, "customer", None)
        return getattr(scope, "customer", None)

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_customer_uuid(self, obj) -> str | None:
        customer = self._resolve_customer(obj)
        return customer.uuid.hex if customer is not None else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_customer_name(self, obj) -> str | None:
        customer = self._resolve_customer(obj)
        return customer.name if customer is not None else None

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_resource_uuid(self, obj) -> str | None:
        """Parent Resource uuid when the scope is a ResourceProject. Used
        by the frontend to deep-link the user's project-scoped roles back
        to the resource detail page (which hosts the Resource projects
        tab). Null for any other scope type."""
        scope = obj.scope
        if scope is None:
            return None
        if scope._meta.model_name == "resourceproject":
            resource = getattr(scope, "resource", None)
            return resource.uuid.hex if resource is not None else None
        return None

    @extend_schema_field(serializers.UUIDField(allow_null=True))
    def get_project_uuid(self, obj) -> str | None:
        """Project uuid for resource and resource_project scopes.
        Lets the frontend check project-scoped permissions (e.g. PROJECT.MANAGER)
        when deciding whether to enable delete/update actions on resource roles."""
        scope = obj.scope
        if scope is None:
            return None
        model_name = scope._meta.model_name
        if model_name == "resource":
            project = getattr(scope, "project", None)
            return project.uuid.hex if project is not None else None
        if model_name == "resourceproject":
            resource = getattr(scope, "resource", None)
            if resource is not None:
                project = getattr(resource, "project", None)
                return project.uuid.hex if project is not None else None
        return None


class MePermissionSerializer(PermissionSerializer):
    """Trimmed permission projection for the ``/api/users/me`` endpoint.

    Keeps only the fields the frontend reads for the current user, dropping
    the ones that are redundant (per-row user identity) or moot for the
    active-only roles returned here. Roughly halves the ``permissions`` array,
    which dominates the ``me`` response.
    """

    class Meta(PermissionSerializer.Meta):
        fields = (
            "role_name",
            "role_uuid",
            "scope_type",
            "scope_uuid",
            "scope_name",
            "customer_uuid",
            "customer_name",
            "project_uuid",
            "resource_uuid",
            "expiration_time",
        )


def _role_change_access(permissions, change):
    """Who UserRoleMutateSerializer.validate lets ``change`` a role.

    Change the two together.
    """
    names = ", ".join(sorted({permission.value for permission in permissions.values()}))
    return access.custom(
        f"Staff, or who holds the permission to {change} roles in the scope's "
        f"type ({names}) on the scope's organization, on the scope itself or "
        "site-wide; a site-wide grant does not reach an organization's or a "
        "service provider's team. A view may name parents of the scope on "
        "which the permission counts too (the project of a resource or of a "
        "resource project), and may let those who oversee the scope do so for "
        "some roles. Only staff and holders on the "
        "organization or site-wide may change their own role in a scope below "
        "the organization."
    )


GRANT_ROLE_ACCESS = _role_change_access(CREATE_PERMISSIONS, "grant")
UPDATE_ROLE_ACCESS = _role_change_access(UPDATE_PERMISSIONS, "change")
REVOKE_ROLE_ACCESS = _role_change_access(DELETE_PERMISSIONS, "revoke")


class UserRoleMutateSerializer(serializers.Serializer):
    if TYPE_CHECKING:
        # Defined by the serializer of each change.
        change: str

        def get_permission(self, scope) -> PermissionEnum | None: ...

    role = serializers.CharField()
    user = serializers.UUIDField()
    expiration_time = serializers.DateTimeField(
        required=False, allow_null=True, input_formats=["%Y-%m-%d", "iso-8601"]
    )

    def validate_role(self, value):
        if is_uuid_like(value):
            field = "uuid"
        else:
            field = "name"
        try:
            return models.Role.objects.get(**{field: value})
        except models.Role.DoesNotExist:
            raise ValidationError("Role is not found.")

    def validate_user(self, value):
        try:
            return User.all_objects.get(uuid=value)
        except User.DoesNotExist:
            raise ValidationError("User is not found.")

    def validate_expiration_time(self, value):
        if value is not None and value < timezone.now():
            raise ValidationError(
                "Expiration time should be greater than current time."
            )
        return value

    def validate(self, data):
        scope = self.context["scope"]
        request = self.context["request"]
        target_user = data["user"]

        customer = get_scope_customer(scope)
        permission = self.get_permission(scope)

        if getattr(scope, "shared", None) is False:
            raise ValidationError("Offering is not available.")

        if customer.blocked or customer.archived:
            raise ValidationError("Customer is not available.")

        view = self.context.get("view")
        get_parents = getattr(view, "get_role_management_parents", None)
        parents = get_parents(scope) if get_parents else []

        if permission is None or not has_permission(request, permission, customer):
            if not has_scope_team_permission(request, permission, scope, parents):
                # UserRoleMixin views may admit someone without the scope's
                # team permission for particular roles, e.g. those overseeing
                # the scope.
                can_manage_by_oversight = getattr(
                    view, "can_manage_role_by_oversight", None
                )
                if not (
                    can_manage_by_oversight
                    and can_manage_by_oversight(scope, data["role"], request)
                ):
                    raise PermissionDenied()

            if target_user == request.user and scope != customer:
                raise ValidationError("User can not manage own role.")

        validate_role_change(
            scope, data["role"], request.user, self.change, user=target_user
        )
        return data


def grant_reason_field(help_text):
    """The optional ``reason`` a grant is made, restored or renewed for,
    stored as ``UserRole.grant_reason``."""
    return serializers.CharField(
        required=False, allow_blank=True, max_length=500, help_text=help_text
    )


class UserRoleCreateSerializer(UserRoleMutateSerializer):
    change = RoleChange.GRANT

    reason = grant_reason_field(
        "Why the role is granted, e.g. 'Contract EHPC-2026-123 signed on "
        "2026-12-01'. Stored on the grant and recorded in the audit event."
    )

    def get_permission(self, scope):
        return get_create_permission(scope)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        scope = self.context["scope"]
        request = self.context["request"]
        target_user = attrs["user"]
        role: models.Role = attrs["role"]

        if not target_user.is_active and not request.user.is_staff:
            raise ValidationError(
                "Only staff users can assign roles to deactivated users."
            )

        validate_role_grant(scope, target_user, role)

        return attrs


class UserRoleUpdateSerializer(UserRoleMutateSerializer):
    change = RoleChange.UPDATE

    reason = grant_reason_field(
        "New reason for the grant, e.g. the contract it now rests on. Replaces "
        "the stored reason and is recorded in the audit event; left out or "
        "blank, the stored reason is kept. expiration_time is set as sent, "
        "so send it along to keep it."
    )

    def get_permission(self, scope):
        return get_update_permission(scope)


class UserRoleDeleteSerializer(UserRoleMutateSerializer):
    change = RoleChange.REVOKE

    def get_permission(self, scope):
        return get_delete_permission(scope)


class UserRoleExpirationTimeSerializer(serializers.Serializer):
    expiration_time = serializers.DateTimeField(allow_null=True)


class GlobalUserRoleCreateSerializer(serializers.Serializer):
    """Grant a site-wide role. The role's scope must be global."""

    role = serializers.CharField()
    user = serializers.UUIDField()
    expiration_time = serializers.DateTimeField(
        required=False, allow_null=True, input_formats=["%Y-%m-%d", "iso-8601"]
    )
    reason = grant_reason_field(
        "Why the role is granted. Stored on the grant and recorded in the audit event."
    )

    def validate_role(self, value):
        field = "uuid" if is_uuid_like(value) else "name"
        try:
            role = models.Role.objects.get(**{field: value})
        except models.Role.DoesNotExist:
            raise ValidationError("Role is not found.")
        global_ct = ContentType.objects.get_by_natural_key(*TYPE_MAP["global"])
        if role.content_type_id != global_ct.id:
            raise ValidationError("Role is not a site-wide role.")
        if not role.is_active:
            raise ValidationError("Role is not active.")
        return role

    def validate_user(self, value):
        try:
            user = User.all_objects.get(uuid=value)
        except User.DoesNotExist:
            raise ValidationError("User is not found.")
        if not user.is_active:
            raise ValidationError("User is not active.")
        return user

    def validate_expiration_time(self, value):
        if value is not None and value < timezone.now():
            raise ValidationError(
                "Expiration time should be greater than current time."
            )
        return value

    def validate(self, attrs):
        scope = get_global_role_scope()
        validate_role_grant(scope, attrs["user"], attrs["role"])
        attrs["scope"] = scope
        return attrs


class UserRolePermissionActionSerializer(serializers.Serializer):
    """Input for revoke/restore actions on a specific user role grant."""

    reason = serializers.CharField(required=False, allow_blank=True, max_length=255)


class UserRoleRestoreSerializer(UserRolePermissionActionSerializer):
    """Input for restoring a grant: why, for the audit event, and what the
    grant now rests on."""

    grant_reason = grant_reason_field(
        "Replaces the reason stored on the grant, e.g. the contract it now "
        "rests on. Left out or blank, the grant keeps its reason."
    )


class RoleHygieneFindingSerializer(serializers.Serializer):
    """One problem found with one role. See waldur_core.permissions.hygiene."""

    check = serializers.CharField()
    severity = serializers.ChoiceField(choices=FindingSeverities.choices)
    role_uuid = serializers.CharField()
    role_name = serializers.CharField()
    role_description = serializers.CharField(allow_blank=True)
    # A ChoiceField rather than a CharField: _scope_type only ever returns a
    # TYPE_MAP key or None, so the generated SDK gets a union instead of a bare
    # string, and the frontend can switch on it without casting.
    scope_type = serializers.ChoiceField(choices=list(TYPE_MAP), allow_null=True)
    is_system_role = serializers.BooleanField()
    message = serializers.CharField()
    details = serializers.DictField()


class RoleHygieneReportSerializer(serializers.Serializer):
    roles_checked = serializers.IntegerField()
    roles_with_findings = serializers.IntegerField()
    error_count = serializers.IntegerField()
    warning_count = serializers.IntegerField()
    info_count = serializers.IntegerField()
    findings = RoleHygieneFindingSerializer(many=True)
