from django.core.exceptions import (
    ValidationError,
)
from django.db import transaction
from django.db.models import (
    Q,
)
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from waldur_core.core import access
from waldur_core.core import serializers as core_serializers
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    has_permission,
)
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.posix import models as posix_models
from waldur_mastermind.marketplace.shared.validators import validate_posix_path

from . import ids as posix_ids
from . import project_groups

# Who PosixIdPoolSerializer.validate lets create a pool: the permission held on
# the organization of the service provider or offering the request names.
# Change the two together.
CREATES_POSIX_ID_POOL = access.permission(
    PermissionEnum.MANAGE_POSIX_ID_POOL,
    ["service_provider.customer", "offering.customer"],
)


class GlauthTreeScopeSerializer(serializers.Serializer):
    """Scope reference inside a glauth tree group entry."""

    type = serializers.ChoiceField(
        choices=["resource", "resource_project", "project", "user"]
    )
    uuid = serializers.CharField()
    name = serializers.CharField(allow_blank=True, allow_null=True)
    slug = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    resource_uuid = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )


GLAUTH_GROUP_KIND_CHOICES = (
    ("project", "project"),
    ("provider_project", "provider_project"),
    ("resource_role", "resource_role"),
    ("resource_project_role", "resource_project_role"),
    ("personal", "personal"),
)


class GlauthTreeGroupSerializer(serializers.Serializer):
    gid = serializers.IntegerField()
    name = serializers.CharField()
    kind = serializers.ChoiceField(choices=GLAUTH_GROUP_KIND_CHOICES)
    scope = GlauthTreeScopeSerializer()
    role = serializers.CharField(allow_null=True)
    members = serializers.ListField(child=serializers.CharField())


class GlauthTreeMembershipSerializer(serializers.Serializer):
    gid = serializers.IntegerField()
    group_name = serializers.CharField()
    kind = serializers.ChoiceField(choices=GLAUTH_GROUP_KIND_CHOICES)
    role = serializers.CharField(allow_null=True)


class GlauthTreeUserSerializer(serializers.Serializer):
    username = serializers.CharField()
    uidnumber = serializers.IntegerField(allow_null=True)
    disabled = serializers.BooleanField()
    personal_group = serializers.IntegerField(allow_null=True)
    mail = serializers.CharField(allow_blank=True, allow_null=True)
    givenname = serializers.CharField(allow_blank=True, allow_null=True)
    sn = serializers.CharField(allow_blank=True, allow_null=True)
    login_shell = serializers.CharField(allow_blank=True, allow_null=True)
    home_dir = serializers.CharField(allow_blank=True, allow_null=True)
    ssh_keys = serializers.ListField(child=serializers.CharField())
    memberships = GlauthTreeMembershipSerializer(many=True)


class GlauthTreeRobotAccountSerializer(serializers.Serializer):
    username = serializers.CharField()
    uidnumber = serializers.IntegerField(allow_null=True)
    personal_group = serializers.IntegerField(allow_null=True)
    login_shell = serializers.CharField(allow_blank=True, allow_null=True)
    home_dir = serializers.CharField(allow_blank=True, allow_null=True)
    ssh_keys = serializers.ListField(child=serializers.CharField())


class GlauthTreeOfferingSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()
    slug = serializers.CharField(allow_null=True, allow_blank=True)


class GlauthTreeSerializer(serializers.Serializer):
    """Structured glauth view returned by `glauth_tree` actions.

    Shared shape consumed by the JSON endpoint and (internally) by the
    TOML emitter so the two stay in sync.
    """

    offering = GlauthTreeOfferingSerializer()
    groups = GlauthTreeGroupSerializer(many=True)
    users = GlauthTreeUserSerializer(many=True)
    robot_accounts = GlauthTreeRobotAccountSerializer(many=True)


class ProviderGlauthTreeSerializer(serializers.Serializer):
    """One GLAuth directory across the offerings of a provider that share accounts."""

    offerings = GlauthTreeOfferingSerializer(many=True)
    groups = GlauthTreeGroupSerializer(many=True)
    users = GlauthTreeUserSerializer(many=True)
    robot_accounts = GlauthTreeRobotAccountSerializer(many=True)
    warnings = serializers.ListField(
        child=serializers.CharField(),
        help_text="Disagreements between the offerings that could not be merged.",
    )


class PosixIdPoolSerializer(
    core_serializers.AugmentedSerializerMixin,
    core_serializers.RestrictedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    service_provider = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=catalog_models.ServiceProvider.objects.all(),
        required=False,
        allow_null=True,
    )
    offering = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=catalog_models.Offering.objects.all(),
        required=False,
        allow_null=True,
    )
    customer_uuid = serializers.ReadOnlyField(source="customer.uuid")
    customer_name = serializers.ReadOnlyField(source="customer.name")
    scope = serializers.ReadOnlyField()
    uid_used = serializers.SerializerMethodField()
    gid_used = serializers.SerializerMethodField()
    group_gid_used = serializers.SerializerMethodField()
    uid_utilization = serializers.SerializerMethodField()
    gid_utilization = serializers.SerializerMethodField()
    group_gid_utilization = serializers.SerializerMethodField()

    class Meta:
        model = posix_models.PosixIdPool
        fields = (
            "url",
            "uuid",
            "created",
            "description",
            "service_provider",
            "offering",
            "min_uid",
            "max_uid",
            "next_uid",
            "min_gid",
            "max_gid",
            "next_gid",
            "min_group_gid",
            "max_group_gid",
            "next_group_gid",
            "customer_uuid",
            "customer_name",
            "scope",
            "uid_used",
            "gid_used",
            "group_gid_used",
            "uid_utilization",
            "gid_utilization",
            "group_gid_utilization",
        )
        protected_fields = ("service_provider", "offering")
        read_only_fields = ("next_uid", "next_gid", "next_group_gid")
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-posix-id-pool-detail",
            },
            "min_group_gid": {
                "help_text": _(
                    "First GID of the range reserved for provider project "
                    "groups. Without it, project groups draw from the GID range."
                )
            },
            "max_group_gid": {
                "help_text": _("Last GID of the range reserved for project groups.")
            },
        }

    def _used(self, pool, namespace) -> int:
        # ``uid_used``/``gid_used`` are annotated by PosixIdPoolViewSet.get_queryset;
        # fall back to 0 on detail views / schema generation where they are absent.
        return getattr(pool, f"{namespace}_used", 0) or 0

    @extend_schema_field(serializers.IntegerField())
    def get_uid_used(self, pool) -> int:
        return self._used(pool, "uid")

    @extend_schema_field(serializers.IntegerField())
    def get_gid_used(self, pool) -> int:
        return self._used(pool, "gid")

    @extend_schema_field(serializers.IntegerField())
    def get_group_gid_used(self, pool) -> int:
        return self._used(pool, "group_gid")

    def _utilization(self, pool, namespace):
        min_v = getattr(pool, f"min_{namespace}")
        max_v = getattr(pool, f"max_{namespace}")
        if min_v is None:
            return None  # namespace not managed by this pool
        capacity = max_v - min_v + 1
        used = self._used(pool, namespace)
        return round(used / capacity * 100, 2) if capacity else 0.0

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_uid_utilization(self, pool):
        return self._utilization(pool, "uid")

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_gid_utilization(self, pool):
        return self._utilization(pool, "gid")

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_group_gid_utilization(self, pool):
        return self._utilization(pool, "group_gid")

    def validate(self, attrs):
        if not self.instance:
            scopes = [attrs.get("service_provider"), attrs.get("offering")]
            if sum(scope is not None for scope in scopes) != 1:
                raise serializers.ValidationError(
                    _("Exactly one of service_provider or offering must be set.")
                )
            scope = next(scope for scope in scopes if scope is not None)
            customer = scope.customer
            if not catalog_models.ServiceProvider.objects.filter(
                customer=customer
            ).exists():
                raise serializers.ValidationError(
                    _("The scope's customer must be a service provider.")
                )
            if isinstance(scope, catalog_models.ServiceProvider):
                scope_exists = posix_models.PosixIdPool.objects.filter(
                    service_provider=scope
                ).exists()
            else:
                scope_exists = posix_models.PosixIdPool.objects.filter(
                    offering=scope
                ).exists()
            if scope_exists:
                raise serializers.ValidationError(
                    _("A POSIX ID pool already exists for this scope.")
                )
            if not has_permission(
                self.context["request"],
                PermissionEnum.MANAGE_POSIX_ID_POOL,
                customer,
            ):
                raise PermissionDenied()

        def field(name, default=None):
            if name in attrs:
                return attrs[name]
            return getattr(self.instance, name) if self.instance else default

        candidate = posix_models.PosixIdPool(
            service_provider=field("service_provider"),
            offering=field("offering"),
            min_uid=field("min_uid"),
            max_uid=field("max_uid"),
            min_gid=field("min_gid"),
            max_gid=field("max_gid"),
            min_group_gid=field("min_group_gid"),
            max_group_gid=field("max_group_gid"),
        )
        # Mirror update()'s high-water-mark handling so validate_pool sees the
        # same next the save will persist. A namespace with no min is unmanaged
        # (next null); a newly-added namespace starts its pointer at min; an
        # existing one rides its pointer down into any shrunk bounds (allowed as
        # long as no *active* value is excluded — the per-namespace guard below).
        for ns in posix_ids.RANGES:
            new_min = getattr(candidate, f"min_{ns}")
            new_max = getattr(candidate, f"max_{ns}")
            # Unmanaged, or a partial (min/max mismatch) namespace validate_pool
            # will reject below — either way leave next null and don't compute
            # on a None bound.
            if new_min is None or new_max is None:
                setattr(candidate, f"next_{ns}", None)
                continue
            current = getattr(self.instance, f"next_{ns}") if self.instance else None
            base = current if current is not None else new_min
            setattr(candidate, f"next_{ns}", min(max(base, new_min), new_max + 1))
        if self.instance:
            candidate.pk = self.instance.pk
        # Reused under a provider lock in create()/update() to close the
        # check-then-save race on the overlap validation.
        self._candidate = candidate
        try:
            posix_ids.validate_pool(candidate)
        except ValidationError as exc:
            raise serializers.ValidationError(exc.messages)

        if self.instance:
            self._check_allocated_values()
        return attrs

    def _check_allocated_values(self):
        """Refuse bounds that would leave allocated values outside every range."""
        new = self._candidate
        # Every active value must stay inside a range recorded in its
        # column: a UID in the UID range, a GID in the GID range or in the
        # group GID range.
        for ns in posix_ids.NAMESPACES:
            ranges = [r for r in posix_ids.RANGES if posix_ids.column(r) == ns]
            active = posix_models.PosixIdentity.objects.filter(
                pool=self.instance,
                released_at__isnull=True,
                **{f"{ns}__isnull": False},
            )
            inside = Q()
            was_inside = Q()
            for r in ranges:
                if getattr(new, f"min_{r}") is not None:
                    inside |= Q(
                        **{
                            f"{ns}__gte": getattr(new, f"min_{r}"),
                            f"{ns}__lte": getattr(new, f"max_{r}"),
                        }
                    )
                if getattr(self.instance, f"min_{r}") is not None:
                    was_inside |= Q(
                        **{
                            f"{ns}__gte": getattr(self.instance, f"min_{r}"),
                            f"{ns}__lte": getattr(self.instance, f"max_{r}"),
                        }
                    )
            # Only values the change pushes out matter: one pinned outside
            # every range on purpose must not block unrelated updates.
            if not was_inside:
                continue
            active = active.filter(was_inside)
            out_of_bounds = active.exclude(inside) if inside else active
            if not out_of_bounds.exists():
                continue
            for r in ranges:
                old_min = getattr(self.instance, f"min_{r}")
                if old_min is None:
                    continue
                pushed_out = out_of_bounds.filter(
                    **{
                        f"{ns}__gte": old_min,
                        f"{ns}__lte": getattr(self.instance, f"max_{r}"),
                    }
                ).order_by(ns)
                if not pushed_out.exists():
                    continue
                values = posix_ids.describe_values(pushed_out, ns)
                if getattr(new, f"min_{r}") is None:
                    message = _(
                        "Cannot remove the %(range)s range: it holds "
                        "allocated values %(values)s."
                    )
                else:
                    message = _(
                        "The new %(range)s range would leave out allocated "
                        "values %(values)s."
                    )
                raise serializers.ValidationError(
                    message % {"range": posix_ids.range_label(r), "values": values}
                )

    def _save_under_provider_lock(self, save):
        # Overlap validation in validate() and the INSERT/UPDATE happen in
        # separate steps, so two concurrent pool creates for one provider can
        # both pass and produce overlapping pools. Serialize them by locking
        # the provider customer, then re-run the overlap check while we hold it.
        with transaction.atomic():
            structure_models.Customer.objects.select_for_update().get(
                pk=self._candidate.customer.pk
            )
            try:
                posix_ids.validate_pool(self._candidate)
            except ValidationError as exc:
                raise serializers.ValidationError(exc.messages)
            if self.instance:
                # The allocator takes the pool lock; holding it here keeps a
                # value from being handed out between the check and the save.
                posix_models.PosixIdPool.objects.select_for_update().get(
                    pk=self.instance.pk
                )
                self._check_allocated_values()
            return save()

    def create(self, validated_data):
        # High-water marks start at the bottom of each managed namespace; an
        # unmanaged namespace (no min) keeps its pointer null.
        for ns in posix_ids.RANGES:
            validated_data[f"next_{ns}"] = validated_data.get(f"min_{ns}")
        return self._save_under_provider_lock(
            lambda: super(PosixIdPoolSerializer, self).create(validated_data)
        )

    def update(self, instance, validated_data):
        # Keep each high-water pointer inside the (possibly changed) bounds so
        # the model's next-in-[min, max+1] check constraint still holds; a
        # newly-added namespace starts at min, a removed one goes null.
        for ns in posix_ids.RANGES:
            new_min = validated_data.get(f"min_{ns}", getattr(instance, f"min_{ns}"))
            new_max = validated_data.get(f"max_{ns}", getattr(instance, f"max_{ns}"))
            if new_min is None:
                setattr(instance, f"next_{ns}", None)
                continue
            current = getattr(instance, f"next_{ns}")
            base = current if current is not None else new_min
            setattr(instance, f"next_{ns}", min(max(base, new_min), new_max + 1))
        return self._save_under_provider_lock(
            lambda: super(PosixIdPoolSerializer, self).update(instance, validated_data)
        )


class PosixIdPoolNamespaceStatsSerializer(serializers.Serializer):
    """Utilization statistics of a single namespace (UID or GID) of a pool."""

    min = serializers.IntegerField()
    max = serializers.IntegerField()
    next = serializers.IntegerField()
    capacity = serializers.IntegerField()
    used = serializers.IntegerField()
    utilization = serializers.FloatField()


class PosixIdPoolStatsSerializer(serializers.Serializer):
    """Per-namespace utilization statistics of a POSIX ID pool."""

    uid = PosixIdPoolNamespaceStatsSerializer(allow_null=True)
    gid = PosixIdPoolNamespaceStatsSerializer(allow_null=True)
    group_gid = PosixIdPoolNamespaceStatsSerializer(
        allow_null=True,
        help_text=_("The range reserved for provider project groups, if any."),
    )
    utilization_threshold = serializers.IntegerField()


class PosixIdPoolRepointChangeSerializer(serializers.Serializer):
    """One POSIX identifier that a re-point moves (read-only)."""

    offering_user_uuid = serializers.CharField()
    offering_uuid = serializers.CharField()
    offering_name = serializers.CharField()
    user_uuid = serializers.CharField()
    username = serializers.CharField()
    namespace = serializers.CharField()
    old_value = serializers.IntegerField(allow_null=True)
    new_value = serializers.IntegerField()


class PosixIdPoolLeftBehindConsumerSerializer(serializers.Serializer):
    """A non-user consumer that keeps its value from the previous pool."""

    kind = serializers.CharField()
    uid = serializers.IntegerField(allow_null=True)
    gid = serializers.IntegerField(allow_null=True)
    identity_uuid = serializers.CharField()


class PosixIdPoolRepointSerializer(serializers.Serializer):
    """Impact of re-pointing an offering's existing accounts onto its own pool."""

    changes = PosixIdPoolRepointChangeSerializer(many=True)
    released = serializers.IntegerField(
        help_text="Identities freed in the previously resolved pool. Their values "
        "are withheld from recycling until an operator returns them."
    )
    retained = serializers.IntegerField(
        help_text="Users whose previous identity stays active because this pool "
        "does not manage every namespace they hold a value in."
    )
    other_consumers = PosixIdPoolLeftBehindConsumerSerializer(
        many=True,
        help_text="Robot accounts and groups of the offering that keep their "
        "values from the previously resolved pool; re-pointing moves offering "
        "accounts only.",
    )


class PosixIdPoolRepointRequestSerializer(serializers.Serializer):
    confirm = serializers.BooleanField(
        help_text="Must be true. Re-pointing rewrites identifiers that the "
        "provider's directory and filesystem already carry, so it is never "
        "applied implicitly - preview it first with repoint_preview."
    )


class PosixIdentitySerializer(serializers.HyperlinkedModelSerializer):
    """Audit view of one allocated identity.

    ``offering`` names the offering that first triggered the allocation; a user
    identity is shared by every offering of the provider that resolves to the
    same pool, so it must not be read as the identity's owner.
    """

    pool_uuid = serializers.ReadOnlyField(source="pool.uuid")
    offering_uuid = serializers.ReadOnlyField(source="offering.uuid", allow_null=True)
    offering_name = serializers.ReadOnlyField(source="offering.name", allow_null=True)
    user_uuid = serializers.ReadOnlyField(source="user.uuid", allow_null=True)
    user_username = serializers.ReadOnlyField(source="user.username", allow_null=True)
    consumer_type = serializers.SerializerMethodField()
    consumer_name = serializers.SerializerMethodField()

    class Meta:
        model = posix_models.PosixIdentity
        fields = (
            "url",
            "uuid",
            "created",
            "uid",
            "gid",
            "released_at",
            "recyclable",
            "pool_uuid",
            "offering_uuid",
            "offering_name",
            "user_uuid",
            "user_username",
            "consumer_type",
            "consumer_name",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-posix-identity-detail",
            },
        }

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_consumer_type(self, identity):
        if identity.user_id:
            return "user"
        return identity.content_type.model if identity.content_type_id else None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_consumer_name(self, identity):
        # Consumer may be deleted (released rows) and some consumer models
        # have no uuid field — fall back to str() rendering only.
        if identity.user_id:
            return str(identity.user)
        consumer = identity.consumer
        return str(consumer) if consumer is not None else None


class ServiceProviderProjectGroupOfferingSerializer(serializers.Serializer):
    uuid = serializers.CharField()
    name = serializers.CharField()


class ProjectPosixGroupSerializer(serializers.Serializer):
    """One POSIX group GID assigned to a project (read-only rollup).

    ``provider_project_group`` rows are the project's groups at a service
    provider: they belong to no single offering, may have no GID yet, and carry
    the group fields below, which the other kinds leave empty.
    """

    kind = serializers.ChoiceField(
        choices=["project_group", "role_group", "provider_project_group"]
    )
    gid = serializers.IntegerField(allow_null=True)
    offering_uuid = serializers.CharField(allow_null=True)
    offering_name = serializers.CharField(allow_null=True)
    provider_name = serializers.CharField()
    role = serializers.CharField(allow_null=True)
    scope_type = serializers.CharField(allow_null=True)
    scope_name = serializers.CharField(allow_null=True)
    scope_uuid = serializers.CharField(allow_null=True)
    group_uuid = serializers.CharField(allow_null=True, default=None)
    group_name = serializers.CharField(allow_null=True, default=None)
    service_provider_uuid = serializers.CharField(allow_null=True, default=None)
    in_use = serializers.BooleanField(allow_null=True, default=None)
    offerings = ServiceProviderProjectGroupOfferingSerializer(many=True, default=list)
    members = serializers.ListField(child=serializers.CharField(), default=list)
    member_count = serializers.IntegerField(allow_null=True, default=None)


class OfferingUserPosixGroupSerializer(serializers.Serializer):
    """A project group GID an offering user belongs to (read-only)."""

    kind = serializers.ChoiceField(choices=["project_group", "provider_project_group"])
    group_name = serializers.CharField(allow_null=True)
    service_provider_name = serializers.CharField(allow_null=True)
    gid = serializers.IntegerField()
    offering_name = serializers.CharField()
    project_name = serializers.CharField(allow_null=True)
    project_uuid = serializers.CharField(allow_null=True)
    customer_name = serializers.CharField(allow_null=True)
    customer_uuid = serializers.CharField(allow_null=True)
    project_accessible = serializers.BooleanField()
    pool_uuid = serializers.CharField(allow_null=True)
    pool_scope = serializers.CharField(allow_null=True)


class PosixSharingOfferingSerializer(serializers.Serializer):
    """An offering that uses a shared POSIX identity (read-only)."""

    uuid = serializers.CharField()
    name = serializers.CharField()


class OfferingUserPosixAllocationSerializer(serializers.Serializer):
    """An offering user's POSIX identifier and the pool it came from (read-only).

    ``namespace`` is ``uid`` or ``gid``; ``pool_*`` / ``scope_*`` are null when
    the value is not tracked by a POSIX ID pool. ``shared_with_offerings`` lists
    the user's other offerings that resolve to the same pool and therefore carry
    the very same value.
    """

    namespace = serializers.CharField()
    value = serializers.IntegerField()
    pool_uuid = serializers.CharField(allow_null=True)
    scope = serializers.CharField(allow_null=True)
    scope_name = serializers.CharField(allow_null=True)
    shared_with_offerings = PosixSharingOfferingSerializer(many=True)


class UserPosixIdentitySerializer(serializers.Serializer):
    """One of a user's POSIX identifiers, consolidated across their accounts.

    One row per ``(pool, namespace, value)``: a UID allocated once for the user
    is reported once, with ``offerings`` naming every account that uses it.
    ``offering_name`` / ``offering_uuid`` repeat the first of those for clients
    written against the previous one-row-per-offering shape; they are deprecated
    and go away once those clients read ``offerings``.
    ``namespace`` is ``uid`` or ``gid``; ``context`` holds the project name for
    group GIDs. ``pool_uuid`` / ``pool_scope`` are null when the value is not
    tracked by a pool.
    """

    namespace = serializers.CharField()
    value = serializers.IntegerField()
    context = serializers.CharField(allow_null=True)
    pool_uuid = serializers.CharField(allow_null=True)
    pool_scope = serializers.CharField(allow_null=True)
    offerings = PosixSharingOfferingSerializer(many=True)
    offering_name = serializers.CharField(
        allow_null=True,
        help_text="Deprecated: the first entry of 'offerings'. The endpoint "
        "used to return one row per offering; read 'offerings' instead.",
    )
    offering_uuid = serializers.CharField(
        allow_null=True,
        help_text="Deprecated: the first entry of 'offerings'. Read "
        "'offerings' instead.",
    )


class OfferingUserPosixAttributesSerializer(serializers.Serializer):
    """Per-user overrides for the GLAuth/LDAP POSIX attributes that the offering
    otherwise derives from its defaults / the range allocator."""

    login_shell = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Login shell for this account (LDAP loginShell).",
    )
    home_directory = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Home directory for this account (LDAP homeDirectory).",
    )
    uidnumber = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=posix_models.PosixIdPool.MIN_ID,
        max_value=posix_models.PosixIdPool.MAX_ID,
        help_text=(
            "Override the account's UID. The value must fall within the "
            "offering's resolved POSIX ID pool and is rejected with 400 if it "
            "is out of range or already held by another active identity."
        ),
    )
    primarygroup = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=posix_models.PosixIdPool.MIN_ID,
        max_value=posix_models.PosixIdPool.MAX_ID,
        help_text=(
            "Override the account's primary GID, under the same pool-range "
            "and uniqueness rules as uidnumber."
        ),
    )

    # login_shell and home_directory sync to LDAP and are consumed by downstream
    # site agents in a root context; reuse the shared safe-absolute-path
    # validator (see ``validate_posix_path``).
    def validate_login_shell(self, value):
        return validate_posix_path(value, "Login shell")

    def validate_home_directory(self, value):
        return validate_posix_path(value, "Home directory")

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError(
                "Provide at least one of login_shell, home_directory, "
                "uidnumber or primarygroup."
            )
        return attrs


class OfferingUserPosixUpdateResponseSerializer(serializers.Serializer):
    """Response of the set_posix_attributes action: the POSIX ids now stored
    for the account plus any non-fatal advisories about the accepted values (a
    reserved id - 65534 or 65535 - or a value of 2^31 or above). Out-of-range
    and already-allocated values are rejected with 400, not warned about."""

    uidnumber = serializers.IntegerField(
        allow_null=True,
        required=False,
        help_text="The UID now stored for the account.",
    )
    primarygroup = serializers.IntegerField(
        allow_null=True,
        required=False,
        help_text="The primary GID now stored for the account.",
    )
    warnings = serializers.ListField(
        child=serializers.CharField(),
        default=list,
        help_text=(
            "Non-fatal advisories about the accepted values: a reserved POSIX "
            "id (65534 or 65535) or a value of 2^31 or above. Out-of-range "
            "and already-allocated values are rejected with 400 instead."
        ),
    )


class ServiceProviderProjectGroupSerializer(
    core_serializers.AugmentedSerializerMixin,
    serializers.HyperlinkedModelSerializer,
):
    """A provider's POSIX group for one project, as a directory writer reads it."""

    service_provider_uuid = serializers.ReadOnlyField(source="service_provider.uuid")
    service_provider_name = serializers.ReadOnlyField(
        source="service_provider.customer.name"
    )
    # Null once the project has been hard-deleted; the group stays.
    project_uuid = serializers.UUIDField(
        source="project.uuid", read_only=True, allow_null=True, format="hex"
    )
    project_name = serializers.CharField(
        source="project.name", read_only=True, allow_null=True
    )
    project_slug = serializers.CharField(
        source="project.slug", read_only=True, allow_null=True
    )
    customer_uuid = serializers.UUIDField(
        source="project.customer.uuid", read_only=True, allow_null=True, format="hex"
    )
    customer_name = serializers.CharField(
        source="project.customer.name", read_only=True, allow_null=True
    )
    customer_slug = serializers.CharField(
        source="project.customer.slug", read_only=True, allow_null=True
    )
    in_use = serializers.SerializerMethodField(
        help_text=_(
            "The project has a non-terminated resource on an offering of the "
            "provider. An unused group keeps its GID."
        )
    )
    offerings = serializers.SerializerMethodField(
        help_text=_(
            "The provider's offerings where the project has a non-terminated resource."
        )
    )
    members = serializers.SerializerMethodField(
        help_text=_(
            "Sorted usernames of the live accounts at the provider of the "
            "users holding an active role in the project."
        )
    )

    class Meta:
        model = posix_models.ServiceProviderProjectGroup
        fields = (
            "url",
            "uuid",
            "name",
            "gid",
            "in_use",
            "service_provider_uuid",
            "service_provider_name",
            "project_uuid",
            "project_name",
            "project_slug",
            "customer_uuid",
            "customer_name",
            "customer_slug",
            "offerings",
            "members",
            "created",
            "modified",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-service-provider-project-group-detail",
            },
        }

    def _details(self, group) -> dict:
        details = self.context.get("group_details")
        if details is None or group.pk not in details:
            details = project_groups.describe([group])
        return details[group.pk]

    def get_in_use(self, group) -> bool:
        in_use = getattr(group, "in_use", None)
        if in_use is None:
            in_use = bool(self._details(group)["offerings"])
        return in_use

    @extend_schema_field(ServiceProviderProjectGroupOfferingSerializer(many=True))
    def get_offerings(self, group):
        return self._details(group)["offerings"]

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_members(self, group):
        return self._details(group)["members"]


def _project_group_gid_field():
    return serializers.IntegerField(
        min_value=posix_models.PosixIdPool.MIN_ID,
        max_value=posix_models.PosixIdPool.MAX_ID,
    )


def _allow_outside_range_field():
    return serializers.BooleanField(
        default=False,
        help_text=_(
            "Accept a GID outside the range project groups draw from, e.g. one "
            "a directory assigned before Waldur managed it."
        ),
    )


class ProjectGroupGidSerializer(serializers.Serializer):
    gid = _project_group_gid_field()
    allow_outside_range = _allow_outside_range_field()


def _resolve_adopt_project(service_provider, reference, request):
    try:
        return project_groups.resolve_project(service_provider, reference, request.user)
    except project_groups.ProjectNotAdoptable as exc:
        raise serializers.ValidationError(str(exc))


def _check_can_pin(service_provider, request):
    # Before any project lookup, so that nobody else learns which projects
    # exist or use the provider.
    if not project_groups.can_pin(request.user, service_provider):
        raise PermissionDenied()


class ProjectGroupEntrySerializer(serializers.Serializer):
    project = serializers.CharField(
        help_text=_(
            "Project UUID, or its slug when exactly one project with that slug "
            "has a resource or order at the service provider."
        )
    )
    gid = _project_group_gid_field()
    name = serializers.CharField(
        required=False,
        help_text=_(
            "Group name, matching ^[a-z_][a-z0-9_-]{0,31}$; derived from the "
            "project slug when omitted."
        ),
    )

    def validate_name(self, value):
        if not project_groups.is_valid_name(value):
            raise serializers.ValidationError(
                _(
                    "A group name must be 1-32 characters of lowercase letters, "
                    "digits, '_' and '-', starting with a letter or '_'."
                )
            )
        return value


class ServiceProviderProjectGroupCreateSerializer(ProjectGroupEntrySerializer):
    service_provider = serializers.SlugRelatedField(
        slug_field="uuid", queryset=catalog_models.ServiceProvider.objects.all()
    )
    allow_outside_range = _allow_outside_range_field()

    def validate(self, attrs):
        request = self.context["request"]
        _check_can_pin(attrs["service_provider"], request)
        try:
            attrs["project"] = _resolve_adopt_project(
                attrs["service_provider"], attrs["project"], request
            )
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({"project": exc.detail})
        return attrs


class ServiceProviderProjectGroupImportSerializer(serializers.Serializer):
    service_provider = serializers.SlugRelatedField(
        slug_field="uuid", queryset=catalog_models.ServiceProvider.objects.all()
    )
    groups = ProjectGroupEntrySerializer(many=True, allow_empty=False)
    allow_outside_range = _allow_outside_range_field()

    def validate(self, attrs):
        request = self.context["request"]
        _check_can_pin(attrs["service_provider"], request)
        errors = {}
        seen_projects = {}
        seen_gids = {}
        for index, entry in enumerate(attrs["groups"]):
            entry_errors = {}
            try:
                entry["project"] = _resolve_adopt_project(
                    attrs["service_provider"], entry["project"], request
                )
            except serializers.ValidationError as exc:
                entry_errors["project"] = exc.detail
            else:
                first = seen_projects.setdefault(entry["project"].pk, index)
                if first != index:
                    entry_errors["project"] = _(
                        "The project is already listed in entry %(first)s."
                    ) % {"first": first}
            first = seen_gids.setdefault(entry["gid"], index)
            if first != index:
                entry_errors["gid"] = _(
                    "GID %(gid)s is already listed in entry %(first)s."
                ) % {"gid": entry["gid"], "first": first}
            if entry_errors:
                errors[index] = entry_errors
        if errors:
            raise serializers.ValidationError({"groups": errors})
        return attrs


class AdoptableProjectSerializer(serializers.Serializer):
    uuid = serializers.UUIDField(format="hex")
    name = serializers.CharField()
    slug = serializers.CharField()
    customer_uuid = serializers.UUIDField(source="customer.uuid", format="hex")
    customer_name = serializers.CharField(source="customer.name")
    group_name = serializers.CharField(
        allow_null=True,
        help_text=_("The project's group at the provider, if it has one."),
    )


class GLAuthPluginOptionsSerializer(serializers.Serializer):
    enable_posix_account = serializers.BooleanField(
        required=False,
        default=True,
        help_text=(
            "Manage a POSIX/LDAP account (UID, GID, home directory, login "
            "shell and GLAuth exposure) for this offering's users. Disable for "
            "offerings that only need a username."
        ),
    )
    resource_role_map = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        default=dict,
        help_text=(
            "Mapping of Waldur role names (on Resource scope) to "
            "emitted role tokens used in group name rendering. Roles "
            "outside the map are skipped. Example: "
            '{"PI": "admin", "Member": "member"}.'
        ),
    )
    resource_project_role_map = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        default=dict,
        help_text=(
            "Mapping of Waldur role names (on ResourceProject scope) to "
            "emitted role tokens. Same semantics as resource_role_map."
        ),
    )
    resource_role_group_template = serializers.CharField(
        required=False,
        default="${resource_slug}_${role_name}",
        help_text=(
            "string.Template for resource-scope role group names. "
            "Variables: ${role_name}, ${resource_slug}, ${customer_slug}, ${project_slug}."
        ),
    )
    resource_project_role_group_template = serializers.CharField(
        required=False,
        default="${resource_slug}_${rp_uuid_short}_${role_name}",
        help_text=(
            "string.Template for resource-project-scope role group "
            "names. Adds ${rp_uuid}, ${rp_uuid_short}, ${project_name} "
            "to the variables available for resource-scope templates."
        ),
    )
    uid_source = serializers.ChoiceField(
        required=False,
        default="pool",
        choices=["pool", "user_attribute"],
        help_text=(
            "Where each offering user's UID comes from: allocated from the "
            "POSIX ID pool (default), or taken from the user's uid_number "
            "attribute (e.g. an OIDC claim). Pair 'user_attribute' with a "
            "GID-only pool to avoid UID collisions."
        ),
    )
    gid_source = serializers.ChoiceField(
        required=False,
        default="pool",
        choices=["pool", "user_attribute"],
        help_text=(
            "Where each offering user's primary GID comes from: the POSIX ID "
            "pool (default), or the user's primary_gid attribute."
        ),
    )
    emit_display_name = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Emit the user's full name as a GLAuth displayName custom "
            "attribute (rendered to LDAP displayName)."
        ),
    )
    emit_waldur_username = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Emit the Waldur username as a GLAuth waldurUsername custom "
            "attribute, alongside the generated POSIX login name."
        ),
    )
