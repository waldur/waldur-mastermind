from django.db.models import Max
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from waldur_core.core import access
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import has_permission
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import models as marketplace_models

from .. import enums, models
from .. import permissions as infosystem_permissions
from . import durations, preflight, protection
from . import timing as dr_timing

# Who may add a package store or a DR profile: whoever may change the
# organization's infosystems. DRStoreSerializer.validate and
# DRProfileSerializer.validate check it; change them together.
CREATES_DR_SETTING = access.permission(PermissionEnum.UPDATE_INFOSYSTEM, ["customer"])

SECRET_KEYS = ("name", "kind", "consumedBy", "description")


class DRStoreSerializer(serializers.HyperlinkedModelSerializer):
    customer = serializers.SlugRelatedField(
        slug_field="uuid", queryset=structure_models.Customer.objects.all()
    )
    secret_key = serializers.CharField(write_only=True)

    class Meta:
        model = models.DRStore
        fields = (
            "url",
            "uuid",
            "name",
            "customer",
            "endpoint",
            "bucket",
            "region",
            "access_key",
            "secret_key",
            "verify_ssl",
            "encryption",
            "object_lock_days",
            "transfer_endpoint",
            "transfer_network",
            "transfer_image",
            "transfer_flavor",
            "created",
            "modified",
        )
        read_only_fields = ("uuid", "created", "modified")
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "infosystem-dr-store-detail"}
        }

    def validate(self, attrs):
        customer = attrs.get("customer") or self.instance.customer
        if (
            self.instance
            and "customer" in attrs
            and attrs["customer"] != self.instance.customer
        ):
            raise serializers.ValidationError(
                {"customer": _("A store stays with its organization.")}
            )
        if not self.instance and not has_permission(
            self.context["request"], PermissionEnum.UPDATE_INFOSYSTEM, customer
        ):
            raise PermissionDenied()
        return attrs


class DRProfileSerializer(serializers.HyperlinkedModelSerializer):
    customer = serializers.SlugRelatedField(
        slug_field="uuid", queryset=structure_models.Customer.objects.all()
    )
    target_offering = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=marketplace_models.Offering.objects.all(),
        required=False,
        allow_null=True,
    )
    target_project = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=structure_models.Project.objects.all(),
        required=False,
        allow_null=True,
    )
    capability_name = serializers.ChoiceField(
        choices=(),
        required=False,
        write_only=True,
        help_text=_("Use a capability descriptor shipped with the portal."),
    )
    target_name = serializers.SerializerMethodField()

    class Meta:
        model = models.DRProfile
        fields = (
            "url",
            "uuid",
            "name",
            "customer",
            "target_offering",
            "target_project",
            "platform",
            "networks",
            "externals",
            "capability",
            "capability_name",
            "target_name",
            "created",
            "modified",
        )
        read_only_fields = ("uuid", "created", "modified")
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "infosystem-dr-profile-detail"}
        }

    def get_fields(self):
        fields = super().get_fields()
        fields["capability_name"].choices = {
            name: name for name in preflight.known_descriptors()
        }
        return fields

    def get_target_name(self, profile) -> str:
        return (profile.capability or {}).get("metadata", {}).get("name", "")

    def validate(self, attrs):
        customer = attrs.get("customer") or self.instance.customer
        if not self.instance and not has_permission(
            self.context["request"], PermissionEnum.UPDATE_INFOSYSTEM, customer
        ):
            raise PermissionDenied()
        project = attrs.get("target_project")
        if project is not None and project.customer_id != customer.id:
            raise serializers.ValidationError(
                {"target_project": _("The project must belong to the organization.")}
            )
        name = attrs.pop("capability_name", None)
        if name:
            attrs["capability"] = preflight.known_descriptors()[name]
        return attrs


@extend_schema_field({"type": "string", "nullable": True, "example": "4h"})
class DurationField(serializers.Field):
    """A duration written as "30m", "4h", "2d" or a number of seconds, and
    read in the largest unit that divides it ("4h"); null when not set."""

    default_error_messages = {
        "invalid": _(
            'A duration such as "30m", "4h" or "2d", or a number of seconds, '
            "of at most ten years."
        )
    }

    def to_internal_value(self, data):
        if data in ("", None):
            return None
        try:
            return durations.parse(data)
        except ValueError:
            self.fail("invalid")

    def to_representation(self, value):
        return durations.normalize(value)


class DRServiceSerializer(serializers.Serializer):
    uuid = serializers.CharField(help_text="The user's uuid.")
    name = serializers.CharField()
    role = serializers.CharField(help_text="The role it holds on the infosystem.")
    last_seen = serializers.DateTimeField(
        allow_null=True,
        help_text="When it last claimed or reported on one of the "
        "infosystem's DR operations.",
    )


class DRProtectionStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=[(status, status) for status in protection.STATUSES],
        help_text="ok: the newest package is younger than the RPO; stale: it "
        "is older, or there is none; none: no RPO is declared.",
    )
    last_backup_at = serializers.DateTimeField(allow_null=True)
    rpo_breached_since = serializers.DateTimeField(allow_null=True)


class DRPolicySerializer(serializers.ModelSerializer):
    store = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.DRStore.objects.all(),
        required=False,
        allow_null=True,
    )
    profiles = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.DRProfile.objects.all(),
        many=True,
        required=False,
    )
    rpo = DurationField(
        source="rpo_seconds",
        required=False,
        allow_null=True,
        help_text='Recovery point objective: "30m", "4h", "2d" or seconds.',
    )
    rto = DurationField(
        source="rto_seconds",
        required=False,
        allow_null=True,
        help_text='Recovery time objective: "30m", "4h", "2d" or seconds.',
    )
    rpo_seconds = serializers.IntegerField(read_only=True, allow_null=True)
    rto_seconds = serializers.IntegerField(read_only=True, allow_null=True)
    dr_services = serializers.SerializerMethodField(
        help_text="The team members an external DR service acts as: their "
        "role on the infosystem lets them execute its DR operations."
    )
    protection_status = serializers.SerializerMethodField(
        help_text="Whether the newest package keeps to the RPO."
    )

    @extend_schema_field(DRServiceSerializer(many=True))
    def get_dr_services(self, policy):
        infosystem = self.context["infosystem"]
        roles = list(infosystem_permissions.dr_service_roles(infosystem))
        users = {role.user_id for role in roles}
        operations = models.DROperation.objects.filter(
            infosystem=infosystem, claimed_by_id__in=users
        )
        claimed = dict(
            operations.values("claimed_by_id")
            .annotate(last=Max("claimed_at"))
            .values_list("claimed_by_id", "last")
        )
        reported = dict(
            operations.values("claimed_by_id")
            .annotate(last=Max("events__received_at"))
            .values_list("claimed_by_id", "last")
        )
        result = []
        for role in roles:
            seen = [
                moment
                for moment in (claimed.get(role.user_id), reported.get(role.user_id))
                if moment
            ]
            user = role.user
            result.append(
                {
                    "uuid": user.uuid.hex,
                    "name": user.full_name or user.username,
                    "role": role.role.name,
                    "last_seen": max(seen) if seen else None,
                }
            )
        return DRServiceSerializer(result, many=True).data

    @extend_schema_field(DRProtectionStatusSerializer())
    def get_protection_status(self, policy):
        if not policy.pk:
            policy.infosystem = self.context["infosystem"]
        state = protection.protection(policy)
        return DRProtectionStatusSerializer(
            {
                "status": state.status,
                "last_backup_at": state.last_backup_at,
                "rpo_breached_since": state.rpo_breached_since,
            }
        ).data

    class Meta:
        model = models.DRPolicy
        fields = (
            "executor",
            "dr_services",
            "store",
            "profiles",
            "schedule",
            "retention",
            "validate_every",
            "rpo",
            "rpo_seconds",
            "rto",
            "rto_seconds",
            "protection_status",
            "criticality",
            "consistency",
            "address_mode",
            "runbook",
            "secrets_required",
            "application_checks",
            "created",
            "modified",
        )
        read_only_fields = ("created", "modified")

    def validate_secrets_required(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError(_("A list of secrets."))
        for item in value:
            if not isinstance(item, dict) or not item.get("name"):
                raise serializers.ValidationError(_("Each secret is named."))
            extra = set(item) - set(SECRET_KEYS)
            if extra:
                # Names only, never values (DRIM §7.1).
                raise serializers.ValidationError(
                    _("Only %(keys)s are kept; values are never stored.")
                    % {"keys": ", ".join(SECRET_KEYS)}
                )
        return value

    def validate_application_checks(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError(_("A list of checks."))
        errors = preflight.check_errors(value)
        if errors:
            raise serializers.ValidationError(errors)
        return value

    def _check_organization_level(self, infosystem, attrs):
        """Quiesced consistency runs commands inside the infosystem's guests,
        and a script check runs a script there: both reach the data plane,
        so only who changes the infosystem through its organization (or
        staff) turns them on. Leaving them as they are needs nothing more."""
        request = self.context["request"]
        if request.user.is_staff or has_permission(
            request, PermissionEnum.UPDATE_INFOSYSTEM, infosystem.customer
        ):
            return
        instance = self.instance
        current = getattr(instance, "consistency", None)
        if (
            attrs.get("consistency") == enums.DRConsistency.QUIESCED
            and current != enums.DRConsistency.QUIESCED
        ):
            raise PermissionDenied(
                _("Only the organization turns on quiesced consistency.")
            )

        def scripts(checks):
            return [
                check
                for check in checks or []
                if isinstance(check, dict)
                and (check.get("type") == "script" or "script" in check)
            ]

        if "application_checks" in attrs:
            existing = scripts(getattr(instance, "application_checks", None))
            if any(
                check not in existing for check in scripts(attrs["application_checks"])
            ):
                raise PermissionDenied(
                    _("Only the organization adds or changes script checks.")
                )

    def validate(self, attrs):
        infosystem = self.context["infosystem"]
        self._check_organization_level(infosystem, attrs)
        store = attrs.get("store")
        if store is not None and store.customer_id != infosystem.customer_id:
            raise serializers.ValidationError(
                {"store": _("The store must belong to the organization.")}
            )
        for profile in attrs.get("profiles", []):
            if profile.customer_id != infosystem.customer_id:
                raise serializers.ValidationError(
                    {"profiles": _("Profiles must belong to the organization.")}
                )
        return attrs


class DRRequestSerializer(serializers.Serializer):
    operation = serializers.ChoiceField(choices=enums.DROperations.CHOICES)


class DRProgressDetailSerializer(serializers.Serializer):
    component = serializers.CharField(required=False)
    artifact = serializers.CharField(required=False)
    step = serializers.ChoiceField(
        choices=[(step, step) for step in enums.DRSteps.ALL], required=False
    )
    bytesDone = serializers.IntegerField(required=False)
    bytesTotal = serializers.IntegerField(required=False)
    itemsDone = serializers.IntegerField(required=False)
    itemsTotal = serializers.IntegerField(required=False)


class DREventSerializer(serializers.ModelSerializer):
    """One event of an operation's timeline, without the large fields a
    stored package carries (its index is on the package)."""

    stage = serializers.SerializerMethodField()
    progress_percent = serializers.SerializerMethodField()
    reason_code = serializers.SerializerMethodField()
    detail = serializers.SerializerMethodField()
    revision = serializers.SerializerMethodField()

    class Meta:
        model = models.DREvent
        fields = (
            "seq",
            "event",
            "stage",
            "progress_percent",
            "reason_code",
            "detail",
            "revision",
            "emitted_at",
            "received_at",
        )

    def get_stage(self, event) -> str | None:
        return event.payload.get("stage")

    def get_progress_percent(self, event) -> int | None:
        return event.payload.get("progressPercent")

    def get_reason_code(self, event) -> str | None:
        return event.payload.get("reasonCode")

    @extend_schema_field(DRProgressDetailSerializer(allow_null=True))
    def get_detail(self, event):
        return event.payload.get("detail")

    def get_revision(self, event) -> str | None:
        return event.payload.get("revision")


class DRStageTimingSerializer(serializers.Serializer):
    stage = serializers.CharField()
    started_at = serializers.DateTimeField()
    finished_at = serializers.DateTimeField(allow_null=True)
    seconds = serializers.IntegerField()


class DRArtifactTimingSerializer(serializers.Serializer):
    artifact = serializers.CharField()
    component = serializers.CharField(allow_null=True)
    started_at = serializers.DateTimeField()
    finished_at = serializers.DateTimeField(allow_null=True)
    seconds = serializers.IntegerField()
    bytes = serializers.IntegerField(allow_null=True)
    step = serializers.CharField(allow_null=True)
    bytes_done = serializers.IntegerField(allow_null=True)
    bytes_total = serializers.IntegerField(allow_null=True)


class DRTimingSerializer(serializers.Serializer):
    """How long the parts took, and the estimated end (see drim/timing.py)."""

    started_at = serializers.DateTimeField(allow_null=True)
    elapsed_seconds = serializers.IntegerField(allow_null=True)
    stages = DRStageTimingSerializer(many=True)
    artifacts = DRArtifactTimingSerializer(many=True)
    eta_seconds = serializers.IntegerField(allow_null=True)
    estimated_end = serializers.DateTimeField(allow_null=True)


class DROperationSerializer(serializers.HyperlinkedModelSerializer):
    infosystem = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    infosystem_name = serializers.ReadOnlyField(source="infosystem.name")
    requested_by_name = serializers.SerializerMethodField()
    progress_detail = serializers.SerializerMethodField(
        help_text="What the DR service last said it was doing."
    )
    timing = serializers.SerializerMethodField(
        help_text="How long each stage and artifact took, and the estimated end."
    )

    class Meta:
        model = models.DROperation
        fields = (
            "url",
            "uuid",
            "infosystem",
            "infosystem_name",
            "operation",
            "parameters",
            "executor",
            "state",
            "stage",
            "progress_percent",
            "reason_code",
            "instructions_ref",
            # The last event's number: a DR service resuming after a restart
            # numbers its next event after it.
            "last_seq",
            "requested_by_name",
            "progress_detail",
            "timing",
            "claimed_at",
            "finished_at",
            "created",
            "modified",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "infosystem-dr-operation-detail",
            }
        }

    @extend_schema_field(DRProgressDetailSerializer(allow_null=True))
    def get_progress_detail(self, operation):
        payload = (
            operation.events.filter(
                event__in=(enums.DREvents.PROGRESS, enums.DREvents.FAILED)
            )
            .order_by("-seq")
            .values_list("payload", flat=True)
            .first()
        )
        return (payload or {}).get("detail")

    @extend_schema_field(DRTimingSerializer())
    def get_timing(self, operation):
        return DRTimingSerializer(dr_timing.timing(operation)).data

    def get_requested_by_name(self, operation) -> str:
        user = operation.requested_by
        return user.full_name or user.username if user else ""


class DRCommandStoreSerializer(serializers.Serializer):
    """The package store a command writes to, without its credentials."""

    uuid = serializers.CharField()
    name = serializers.CharField()
    endpoint = serializers.CharField()
    region = serializers.CharField(allow_blank=True)
    bucket = serializers.CharField()
    encryption = serializers.CharField()


class DRCommandSerializer(serializers.Serializer):
    """The command as a DR service fetches it (DRIM §9.2)."""

    protocolVersion = serializers.CharField()
    taskId = serializers.CharField()
    infosystemId = serializers.CharField()
    operation = serializers.CharField()
    parameters = serializers.DictField()
    requestedBy = serializers.CharField()
    issuedAt = serializers.CharField()
    state = serializers.CharField()
    store = DRCommandStoreSerializer(required=False)
    manifest = serializers.DictField(required=False)


class DREventRequestSerializer(serializers.Serializer):
    """An event a DR service posts (DRIM §9.3). Fields outside the event's own
    vocabulary are dropped."""

    protocolVersion = serializers.CharField()
    taskId = serializers.CharField(required=False)
    seq = serializers.IntegerField()
    event = serializers.ChoiceField(choices=[(e, e) for e in enums.DREvents.ALL])
    emittedAt = serializers.CharField(required=False)
    state = serializers.CharField(required=False)
    stage = serializers.CharField(required=False)
    progressPercent = serializers.IntegerField(
        required=False, min_value=0, max_value=100
    )
    instructionsRef = serializers.CharField(required=False)
    reasonCode = serializers.CharField(required=False)
    revision = serializers.CharField(required=False)
    sizeBytes = serializers.IntegerField(required=False)
    indexChecksum = serializers.CharField(required=False)
    packageFormatVersion = serializers.CharField(required=False)
    index = serializers.DictField(required=False)
    capture = serializers.DictField(required=False)
    consistency = serializers.DictField(required=False)
    verdict = serializers.CharField(required=False)
    checks = serializers.ListField(child=serializers.DictField(), required=False)
    executed = serializers.IntegerField(required=False)
    detail = serializers.DictField(
        required=False,
        help_text="Where the work is: component (manifest name), artifact "
        "(package path), step, bytesDone/bytesTotal, itemsDone/itemsTotal.",
    )


class DREventResultSerializer(serializers.Serializer):
    applied = serializers.BooleanField(
        help_text=_("False when the event was a duplicate or out of order.")
    )
    state = serializers.CharField()


class DRPackageSerializer(serializers.HyperlinkedModelSerializer):
    infosystem = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    operation = serializers.SlugRelatedField(
        slug_field="uuid", read_only=True, allow_null=True
    )
    store_name = serializers.ReadOnlyField(source="store.name", allow_null=True)
    artifacts_count = serializers.SerializerMethodField()

    class Meta:
        model = models.DRPackage
        fields = (
            "url",
            "uuid",
            "infosystem",
            "operation",
            "store_name",
            "revision",
            "size_bytes",
            "index_checksum",
            "package_format_version",
            "capture",
            "artifacts_count",
            "validation_summary",
            "last_validated",
            "created",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "infosystem-dr-package-detail"}
        }

    def get_artifacts_count(self, package) -> int:
        return len((package.index or {}).get("artifacts", {}))


class DRPackageDetailSerializer(DRPackageSerializer):
    class Meta(DRPackageSerializer.Meta):
        fields = DRPackageSerializer.Meta.fields + ("manifest", "index")
        read_only_fields = fields


class DRManifestSerializer(serializers.Serializer):
    manifest = serializers.DictField(allow_null=True)
    errors = serializers.ListField(child=serializers.CharField())


class DRPreflightRowSerializer(serializers.Serializer):
    area = serializers.CharField()
    item = serializers.CharField()
    support = serializers.ChoiceField(choices=[(s, s) for s in preflight.SUPPORT_ORDER])
    why = serializers.CharField()
    status = serializers.CharField()
    evidence = serializers.CharField(allow_blank=True)


class DRPreflightSerializer(serializers.Serializer):
    target = serializers.CharField(allow_blank=True)
    rows = DRPreflightRowSerializer(many=True)
    blocking = serializers.IntegerField()
    degraded = serializers.IntegerField()
    dropped = serializers.IntegerField()
    unknown = serializers.IntegerField()
    unverified = serializers.IntegerField()
