import ipaddress
import socket
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.db.models import Max
from django.utils import timezone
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
from . import durations, preflight, protection, validation
from . import timing as dr_timing

# Who may add a package store or a DR profile: whoever may change the
# organization's infosystems. DRStoreSerializer.validate and
# DRProfileSerializer.validate check it; change them together.
CREATES_DR_SETTING = access.permission(PermissionEnum.UPDATE_INFOSYSTEM, ["customer"])

SECRET_KEYS = ("name", "kind", "consumedBy", "description")

# Cloud metadata services the portal must never be pointed at, beside the
# link-local range that holds most of them.
METADATA_HOSTS = {"metadata.google.internal", "metadata.goog"}


def _local_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified


def validate_store_endpoint(value: str) -> str:
    """An S3 endpoint the portal itself connects to: http or https, and not
    a loopback, link-local or metadata address, which would let whoever
    configures a store reach services on the portal's own host."""
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise serializers.ValidationError(_("An http or https URL."))
    if settings.WALDUR_INFOSYSTEM["DR_STORE_ALLOW_LOCAL_ENDPOINTS"]:
        return value
    host = parts.hostname.lower().rstrip(".")
    refused = serializers.ValidationError(
        _("A store cannot live on a loopback, link-local or metadata address.")
    )
    if host == "localhost" or host.endswith(".localhost") or host in METADATA_HOSTS:
        raise refused
    if _local_address(host):
        raise refused
    try:
        resolved = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        # Unresolvable now: nothing to tell, and the store will not work
        # until it resolves.
        resolved = set()
    if any(_local_address(address) for address in resolved):
        raise refused
    return value


def holds_organization_update(request, customer) -> bool:
    """Whether the caller may change the organization's infosystems, as
    their organization: staff, or the permission held on the organization."""
    cache = request.__dict__.setdefault("_dr_organization_update", {})
    if customer.pk not in cache:
        cache[customer.pk] = has_permission(
            request, PermissionEnum.UPDATE_INFOSYSTEM, customer
        )
    return cache[customer.pk]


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
            "url": {"lookup_field": "uuid", "view_name": "infosystem-dr-store-detail"},
            "access_key": {
                "help_text": _(
                    "Shown only to those who may change the organization's infosystems."
                )
            },
        }

    def validate_endpoint(self, value):
        return validate_store_endpoint(value)

    def to_representation(self, store):
        data = super().to_representation(store)
        request = self.context.get("request")
        if request is None or not holds_organization_update(request, store.customer):
            data.pop("access_key", None)
        return data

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

    def validate_target_offering(self, offering):
        if offering is None:
            return offering
        user = self.context["request"].user
        candidates = marketplace_models.Offering.objects.filter(pk=offering.pk)
        if not (
            candidates.filter_for_user(user).exists()
            or candidates.filter_by_ordering_availability_for_user(user).exists()
        ):
            raise serializers.ValidationError(_("Offering not found."))
        return offering

    def validate(self, attrs):
        customer = attrs.get("customer") or self.instance.customer
        if (
            self.instance
            and "customer" in attrs
            and attrs["customer"] != self.instance.customer
        ):
            raise serializers.ValidationError(
                {"customer": _("A profile stays with its organization.")}
            )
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


class DRLastValidationSerializer(serializers.Serializer):
    run_uuid = serializers.CharField()
    number = serializers.IntegerField()
    verdict = serializers.ChoiceField(choices=enums.DRValidationVerdicts.CHOICES)
    finished_at = serializers.DateTimeField(allow_null=True)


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
    validate_every = DurationField(
        source="validate_every_seconds",
        required=False,
        allow_null=True,
        help_text='How often the newest package is validated: "1d", "7d" or '
        "seconds; never when empty.",
    )
    validate_every_seconds = serializers.IntegerField(read_only=True, allow_null=True)
    last_validation = serializers.SerializerMethodField(
        help_text="The infosystem's latest validation run."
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
    report_key = serializers.SerializerMethodField(
        help_text="pinned when validation reports must be signed with the key "
        "report_key_fingerprint names; unpinned when any key is accepted."
    )

    @extend_schema_field(serializers.ChoiceField(choices=("pinned", "unpinned")))
    def get_report_key(self, policy):
        return "pinned" if policy.report_key_fingerprint else "unpinned"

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

    @extend_schema_field(DRLastValidationSerializer(allow_null=True))
    def get_last_validation(self, policy):
        run = validation.last_run(self.context["infosystem"])
        if run is None:
            return None
        return DRLastValidationSerializer(
            {
                "run_uuid": run.uuid.hex,
                "number": run.number,
                "verdict": run.verdict,
                "finished_at": run.finished_at,
            }
        ).data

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
            "validate_every_seconds",
            "last_validation",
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
            "report_key_fingerprint",
            "report_key",
            "created",
            "modified",
        )
        read_only_fields = ("created", "modified")

    def validate_report_key_fingerprint(self, value):
        if value and not validation.FINGERPRINT.match(value):
            raise serializers.ValidationError(_("Not a key fingerprint."))
        return value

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
        if "report_key_fingerprint" in attrs and attrs[
            "report_key_fingerprint"
        ] != getattr(self.instance, "report_key_fingerprint", ""):
            # The pin is what makes a forged report detectable, so the team
            # that runs the DR service cannot move it: only the organization.
            if not has_permission(
                self.context["request"],
                PermissionEnum.UPDATE_INFOSYSTEM,
                infosystem.customer,
            ):
                raise PermissionDenied(
                    _("Only the organization may pin the report signing key.")
                )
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
    revision = serializers.CharField(
        required=False,
        max_length=64,
        help_text="validate: the package revision; the newest complete one by default.",
    )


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

    def _events(self, operation) -> list:
        """The operation's events in order, from the list's prefetch when it
        made one, read once per operation otherwise."""
        cached = getattr(operation, "_dr_events", None)
        if cached is None:
            cached = sorted(operation.events.all(), key=lambda event: event.seq)
            operation._dr_events = cached
        return cached

    @extend_schema_field(DRProgressDetailSerializer(allow_null=True))
    def get_progress_detail(self, operation):
        for event in reversed(self._events(operation)):
            if event.event in (enums.DREvents.PROGRESS, enums.DREvents.FAILED):
                return (event.payload or {}).get("detail")
        return None

    @extend_schema_field(DRTimingSerializer())
    def get_timing(self, operation):
        return DRTimingSerializer(
            dr_timing.timing(operation, self._events(operation))
        ).data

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
    seq = serializers.IntegerField(min_value=0, max_value=2**31 - 1)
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
    levels = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        help_text="validation-summary: level, verdict and durationSeconds per "
        "check level.",
    )
    cloneSeconds = serializers.FloatField(required=False)
    tornDown = serializers.BooleanField(required=False)
    report = serializers.DictField(
        required=False,
        help_text="validation-summary: the signed report's path, sha256, "
        "signatureAlgorithm and publicKeyFingerprint.",
    )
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


class DRValidationCheckSerializer(serializers.Serializer):
    name = serializers.CharField()
    verdict = serializers.ChoiceField(choices=enums.DRCheckVerdicts.CHOICES)
    modeAchieved = serializers.CharField(required=False)


class DRValidationLevelSerializer(serializers.ModelSerializer):
    checks = DRValidationCheckSerializer(many=True, read_only=True)

    class Meta:
        model = models.DRValidationLevel
        fields = ("level", "verdict", "seconds", "checks")
        read_only_fields = fields


class DRValidationRunSerializer(serializers.HyperlinkedModelSerializer):
    infosystem = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    infosystem_name = serializers.ReadOnlyField(source="infosystem.name")
    customer_uuid = serializers.ReadOnlyField(source="infosystem.customer.uuid")
    customer_name = serializers.ReadOnlyField(source="infosystem.customer.name")
    operation = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    package = serializers.SlugRelatedField(
        slug_field="uuid", read_only=True, allow_null=True
    )
    levels = DRValidationLevelSerializer(many=True, read_only=True)

    class Meta:
        model = models.DRValidationRun
        fields = (
            "url",
            "uuid",
            "infosystem",
            "infosystem_name",
            "customer_uuid",
            "customer_name",
            "operation",
            "package",
            "revision",
            "number",
            "verdict",
            "started_at",
            "finished_at",
            "executed",
            "clone_seconds",
            "torn_down",
            "report_path",
            "report_sha256",
            "signature_algorithm",
            "public_key_fingerprint",
            "reason_code",
            "levels",
            "created",
        )
        read_only_fields = fields
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "infosystem-dr-validation-detail",
            }
        }


# Who may share an infosystem's status: whoever may change the infosystem.
# DRStatusLinkSerializer.validate checks it.
CREATES_STATUS_LINK = infosystem_permissions.declared(
    PermissionEnum.UPDATE_INFOSYSTEM, "infosystem"
)
# The longest a status link may live.
MAX_STATUS_LINK_DAYS = 366


class DRStatusLinkSerializer(serializers.HyperlinkedModelSerializer):
    infosystem = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.Infosystem.objects.all()
    )
    infosystem_name = serializers.ReadOnlyField(source="infosystem.name")
    created_by_name = serializers.SerializerMethodField()
    is_active = serializers.BooleanField(read_only=True)

    class Meta:
        model = models.DRStatusLink
        fields = (
            "url",
            "uuid",
            "infosystem",
            "infosystem_name",
            "note",
            "expires_at",
            "revoked_at",
            "is_active",
            "created_by_name",
            "created",
        )
        read_only_fields = ("uuid", "revoked_at", "created")
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "infosystem-dr-status-link-detail",
            }
        }

    def get_created_by_name(self, link) -> str:
        user = link.created_by
        return user.full_name or user.username if user else ""

    def validate_expires_at(self, value):
        now = timezone.now()
        if value <= now:
            raise serializers.ValidationError(_("The link must expire in the future."))
        if value > now + timedelta(days=MAX_STATUS_LINK_DAYS):
            raise serializers.ValidationError(_("A link may live for a year at most."))
        return value

    def validate(self, attrs):
        if not infosystem_permissions.can(
            self.context["request"],
            PermissionEnum.UPDATE_INFOSYSTEM,
            attrs["infosystem"],
        ):
            raise PermissionDenied()
        return attrs


class DRStatusLinkCreatedSerializer(DRStatusLinkSerializer):
    token = serializers.CharField(
        read_only=True,
        help_text="Shown this once: only its hash is kept.",
    )
    public_url = serializers.CharField(read_only=True)

    class Meta(DRStatusLinkSerializer.Meta):
        fields = DRStatusLinkSerializer.Meta.fields + ("token", "public_url")


class DRPublicValidationSerializer(serializers.Serializer):
    verdict = serializers.ChoiceField(choices=enums.DRValidationVerdicts.CHOICES)
    finished_at = serializers.DateTimeField(allow_null=True)


class DRPublicStatusSerializer(serializers.Serializer):
    """What a status link shows; nothing else of the infosystem."""

    infosystem_name = serializers.CharField()
    organization_name = serializers.CharField()
    rpo = serializers.CharField(allow_null=True)
    rto = serializers.CharField(allow_null=True)
    protection_status = serializers.ChoiceField(
        choices=[(status, status) for status in protection.STATUSES]
    )
    last_backup_at = serializers.DateTimeField(allow_null=True)
    last_validation = DRPublicValidationSerializer(allow_null=True)
    validations = DRPublicValidationSerializer(many=True)
    generated_at = serializers.DateTimeField()
