import ipaddress
import socket
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from django.conf import settings
from django.db.models import Field, Max
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from waldur_core.core import access, contributions
from waldur_core.core.enums import FindingSeverities
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import Role
from waldur_core.permissions.utils import has_permission
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models

from .. import enums, models
from .. import permissions as environment_permissions
from . import durations, gates, preflight, protection, recovery, timeline, validation
from . import manifest as manifest_module
from . import plan as dr_plan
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
        # An IP address: the first item is a number for other families only.
        resolved = {cast(str, info[4][0]) for info in socket.getaddrinfo(host, None)}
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

    def validate_encryption(self, value):
        if value in enums.UNSUPPORTED_DR_ENCRYPTION:
            raise serializers.ValidationError(enums.UNSUPPORTED_DR_ENCRYPTION_MESSAGE)
        return value

    def to_representation(self, store):
        data = super().to_representation(store)
        request = self.context.get("request")
        if request is None or not holds_organization_update(request, store.customer):
            data.pop("access_key", None)
        return data

    def validate(self, attrs):
        # Required of a new row, so without it there is an instance.
        customer = attrs.get("customer") or cast(models.DRStore, self.instance).customer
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
        queryset=catalog_models.Offering.objects.all(),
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
        capability_name = cast(serializers.ChoiceField, fields["capability_name"])
        capability_name.choices = {name: name for name in preflight.known_descriptors()}
        return fields

    def get_target_name(self, profile) -> str:
        return (profile.capability or {}).get("metadata", {}).get("name", "")

    def _object(self, value):
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError(_("Must be an object."))
        return value

    def _list(self, value):
        if value is not None and not isinstance(value, list):
            raise serializers.ValidationError(_("Must be a list."))
        return value

    def validate_platform(self, value):
        return self._object(value)

    def validate_capability(self, value):
        return self._object(value)

    def validate_networks(self, value):
        return self._list(value)

    def validate_externals(self, value):
        return self._list(value)

    def validate_target_offering(self, offering):
        if offering is None:
            return offering
        user = self.context["request"].user
        candidates = catalog_models.Offering.objects.filter(pk=offering.pk)
        if not (
            candidates.filter_for_user(user).exists()
            or candidates.filter_by_ordering_availability_for_user(user).exists()
        ):
            raise serializers.ValidationError(_("Offering not found."))
        return offering

    def validate(self, attrs):
        # Required of a new row, so without it there is an instance.
        customer = (
            attrs.get("customer") or cast(models.DRProfile, self.instance).customer
        )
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
        self._validate_shapes(attrs)
        return attrs

    def _validate_shapes(self, attrs):
        """What a profile adds to manifests and pre-flight reports must have
        the shape the DRIM schemas give it: a malformed value would otherwise
        break every manifest and report of the infosystems that use it."""

        def value(name):
            if name in attrs:
                return attrs[name]
            return getattr(self.instance, name, None) if self.instance else None

        entry = manifest_module.profile_entry(
            models.DRProfile(
                name=value("name") or "profile",
                platform=value("platform") or {},
                networks=value("networks") or [],
                externals=value("externals") or [],
            )
        )
        problems = preflight.profile_errors(entry)
        if problems:
            raise serializers.ValidationError(
                {
                    "platform": _("Not a valid DRIM profile: %s")
                    % "; ".join(problems[:3])
                }
            )
        capability = value("capability")
        if capability:
            problems = preflight.descriptor_errors(capability)
            if problems:
                raise serializers.ValidationError(
                    {
                        "capability": _("Not a valid capability descriptor: %s")
                        % "; ".join(problems[:3])
                    }
                )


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
    verdict = serializers.ChoiceField(choices=enums.DRValidationVerdicts.choices)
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
        help_text="pinned when validation reports must name the key "
        "report_key_fingerprint names, and locate the signed report; unpinned "
        "when any key is accepted. Waldur compares the reported key only: the "
        "signature is verified offline, from the report in the package store."
    )

    @extend_schema_field(serializers.ChoiceField(choices=("pinned", "unpinned")))
    def get_report_key(self, policy):
        return "pinned" if policy.report_key_fingerprint else "unpinned"

    @extend_schema_field(DRServiceSerializer(many=True))
    def get_dr_services(self, policy):
        environment = self.context["environment"]
        roles = list(environment_permissions.dr_service_roles(environment))
        users = {role.user_id for role in roles}
        operations = models.DROperation.objects.filter(
            environment=environment, claimed_by_id__in=users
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
        run = validation.last_run(self.context["environment"])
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
            policy.environment = self.context["environment"]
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
            "consistency",
            "address_mode",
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

    def _check_organization_level(self, environment, attrs):
        """Quiesced consistency runs commands inside the infosystem's guests,
        and a script check runs a script there: both reach the data plane,
        so only who changes the infosystem through its organization (or
        staff) turns them on. Leaving them as they are needs nothing more."""
        request = self.context["request"]
        if request.user.is_staff or has_permission(
            request, PermissionEnum.UPDATE_INFOSYSTEM, environment.customer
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
        environment = self.context["environment"]
        self._check_organization_level(environment, attrs)
        if "report_key_fingerprint" in attrs and attrs[
            "report_key_fingerprint"
        ] != getattr(self.instance, "report_key_fingerprint", ""):
            # The pin is the key an offline check verifies report signatures
            # against, so the team that runs the DR service cannot move it:
            # only the organization.
            if not has_permission(
                self.context["request"],
                PermissionEnum.UPDATE_INFOSYSTEM,
                environment.customer,
            ):
                raise PermissionDenied(
                    _("Only the organization may pin the report signing key.")
                )
        store = attrs.get("store")
        if store is not None and store.customer_id != environment.customer_id:
            raise serializers.ValidationError(
                {"store": _("The store must belong to the organization.")}
            )
        for profile in attrs.get("profiles", []):
            if profile.customer_id != environment.customer_id:
                raise serializers.ValidationError(
                    {"profiles": _("Profiles must belong to the organization.")}
                )
        return attrs


class DRRequestSerializer(serializers.Serializer):
    operation = serializers.ChoiceField(choices=enums.DROperations.choices)
    revision = serializers.CharField(
        required=False,
        max_length=64,
        help_text="validate and recover: the package revision; the newest "
        "complete one by default.",
    )
    profile = serializers.UUIDField(
        required=False,
        help_text="recover: the target profile, one of the DR policy's; its "
        "first by default.",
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
    # Why a failed or aborted operation stopped (DRIM §9.7).
    cause = serializers.ChoiceField(
        choices=[(c, c) for c in enums.DRFailureCauses.ALL], required=False
    )
    gate = serializers.CharField(required=False)
    profile = serializers.CharField(required=False)
    resource = serializers.ChoiceField(
        choices=[(r, r) for r in enums.DRFailureResources.ALL], required=False
    )
    limit = serializers.ChoiceField(
        choices=[(r, r) for r in enums.DRFailureLimits.ALL], required=False
    )
    incident = serializers.CharField(required=False)


class DRFailureReferencesSerializer(serializers.Serializer):
    """What a failure refers to: names the manifest carries, a package path,
    a gate, a target profile, an enumerated resource or quota, and the
    incident reference the DR service logged the error under."""

    component = serializers.CharField(required=False)
    artifact = serializers.CharField(required=False)
    gate = serializers.CharField(required=False)
    profile = serializers.CharField(required=False)
    resource = serializers.ChoiceField(
        choices=[(r, r) for r in enums.DRFailureResources.ALL], required=False
    )
    limit = serializers.ChoiceField(
        choices=[(r, r) for r in enums.DRFailureLimits.ALL], required=False
    )
    incident = serializers.CharField(required=False)


class DRFailureSerializer(serializers.Serializer):
    """Why an operation failed or was aborted (DRIM §9.7)."""

    reason_code = serializers.CharField()
    cause = serializers.ChoiceField(
        choices=[(c, c) for c in enums.DRFailureCauses.ALL], allow_null=True
    )
    detail = DRFailureReferencesSerializer()


class DREventSerializer(serializers.ModelSerializer):
    """One event of an operation's timeline, without the large fields a
    stored package carries (its index is on the package). ``source`` tells
    an event the portal wrote when it ended the operation itself from one
    the DR service posted; ``user_uuid`` and ``user_name`` name who asked
    for an abort the portal carried out."""

    stage = serializers.SerializerMethodField()
    progress_percent = serializers.SerializerMethodField()
    reason_code = serializers.SerializerMethodField()
    detail = serializers.SerializerMethodField()
    revision = serializers.SerializerMethodField()
    user_uuid = serializers.SerializerMethodField()
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = models.DREvent
        fields = (
            "seq",
            "event",
            "source",
            "stage",
            "progress_percent",
            "reason_code",
            "detail",
            "revision",
            "user_uuid",
            "user_name",
            "emitted_at",
            "received_at",
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_user_uuid(self, event):
        return event.user.uuid.hex if event.user_id else None

    def get_user_name(self, event) -> str:
        user = event.user if event.user_id else None
        return (user.full_name or user.username) if user else ""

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


class DRGateConfirmationSerializer(serializers.Serializer):
    secret_name = serializers.CharField()
    given = serializers.IntegerField()
    # Serializer field name shadows DRF Field attribute.
    required = serializers.IntegerField()  # ty: ignore[invalid-assignment]
    confirmed_by = serializers.ListField(child=serializers.CharField())


class DRGateViewerSerializer(serializers.Serializer):
    can_act = serializers.BooleanField()
    secrets = serializers.ListField(
        child=serializers.CharField(),
        help_text="The secrets the caller may still confirm (secret gates).",
    )
    reason = serializers.CharField(allow_blank=True)


class DRGateRunSerializer(serializers.Serializer):
    """A gate the recovery reached, as the gate card shows it."""

    uuid = serializers.CharField()
    gate = serializers.CharField(help_text="The gate's id: its uuid.")
    title = serializers.CharField()
    kind = serializers.ChoiceField(choices=enums.DRGateKinds.choices)
    operation = serializers.ChoiceField(choices=enums.DRGateOperations.choices)
    position = serializers.ChoiceField(choices=enums.DRGatePositions.choices)
    level = serializers.IntegerField(
        allow_null=True, help_text="A before-level gate's boot level."
    )
    instructions = serializers.CharField(allow_blank=True)
    state = serializers.ChoiceField(choices=enums.DRGateRunStates.choices)
    opened_at = serializers.DateTimeField()
    deadline = serializers.DateTimeField()
    cleared_at = serializers.DateTimeField(allow_null=True)
    waited_seconds = serializers.IntegerField()
    timeout_seconds = serializers.IntegerField(allow_null=True)
    approvals_given = serializers.IntegerField()
    approvals_required = serializers.IntegerField()
    approvers = serializers.ListField(child=serializers.CharField())
    confirmations = DRGateConfirmationSerializer(many=True)
    owner_role = serializers.CharField(allow_blank=True)
    completed_by = serializers.CharField(allow_blank=True)
    you = DRGateViewerSerializer(
        required=False,
        help_text="What the caller may do at this gate, and why not.",
    )


class DROperationSerializer(serializers.HyperlinkedModelSerializer):
    if TYPE_CHECKING:
        context: dict[str, Any]

    environment = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    environment_name = serializers.ReadOnlyField(source="environment.name")
    requested_by_name = serializers.SerializerMethodField()
    requested_by_uuid = serializers.SerializerMethodField()
    progress_detail = serializers.SerializerMethodField(
        help_text="What the DR service last said it was doing."
    )
    timing = serializers.SerializerMethodField(
        help_text="How long each stage and artifact took, and the estimated end."
    )
    gates = serializers.SerializerMethodField(
        help_text="The gates the recovery has reached, with who has acted."
    )
    failure = serializers.SerializerMethodField(
        help_text="Why the operation failed or was aborted: its reason code, "
        "the cause and what it refers to; null otherwise."
    )

    class Meta:
        model = models.DROperation
        fields = (
            "url",
            "uuid",
            "environment",
            "environment_name",
            "operation",
            "parameters",
            "state",
            "stage",
            "progress_percent",
            "reason_code",
            "failure",
            "instructions_ref",
            # The last event's number: a DR service resuming after a restart
            # numbers its next event after it.
            "last_seq",
            "requested_by_name",
            "requested_by_uuid",
            "progress_detail",
            "timing",
            "gates",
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

    @extend_schema_field(DRFailureSerializer(allow_null=True))
    def get_failure(self, operation):
        return timeline.failure(operation, self._events(operation))

    @extend_schema_field(DRTimingSerializer())
    def get_timing(self, operation):
        return DRTimingSerializer(
            dr_timing.timing(operation, self._events(operation))
        ).data

    def get_requested_by_name(self, operation) -> str:
        user = operation.requested_by
        return user.full_name or user.username if user else ""

    def _is_gate_approver(self, request, environment) -> bool:
        """Whether the caller approves the infosystem's gates, worked out once
        per infosystem for a whole list."""
        return contributions.RenderContext(self.context).memo(
            ("drim.gate_approver", environment.pk),
            lambda: environment_permissions.is_gate_approver(request, environment),
        )

    @extend_schema_field(DRGateRunSerializer(many=True))
    def get_gates(self, operation):
        # The list prefetches the runs with their actions; sorted here so
        # that the prefetched rows are used as they are.
        runs = sorted(operation.gate_runs.all(), key=lambda r: (r.opened_at, r.pk))
        if not runs:
            return []
        request = self.context.get("request")
        rows = []
        for run in runs:
            row = gates.progress(run)
            if request is not None and request.user.is_authenticated:
                approver = (
                    self._is_gate_approver(request, operation.environment)
                    if run.spec.get("kind")
                    in (enums.DRGateKinds.APPROVAL, enums.DRGateKinds.SECRET)
                    else None
                )
                row["you"] = gates.viewer(run, operation, request, is_approver=approver)
            rows.append(row)
        return DRGateRunSerializer(rows, many=True).data

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_requested_by_uuid(self, operation):
        return operation.requested_by.uuid.hex if operation.requested_by else None


class DRCommandStoreSerializer(serializers.Serializer):
    """The package store a command writes to, without its credentials."""

    uuid = serializers.CharField()
    name = serializers.CharField()
    endpoint = serializers.CharField()
    region = serializers.CharField(allow_blank=True)
    bucket = serializers.CharField()
    encryption = serializers.CharField()


class DRCommandGateSerializer(serializers.Serializer):
    """A gate of a recovery or a validation as its DR service polls it: once
    ``state`` is cleared, the service moves on from WAITING_INPUT."""

    id = serializers.CharField()
    position = serializers.ChoiceField(choices=enums.DRGatePositions.choices)
    level = serializers.IntegerField(
        required=False, help_text="before-level only: the boot level."
    )
    kind = serializers.ChoiceField(choices=enums.DRGateKinds.choices)
    state = serializers.ChoiceField(choices=enums.DRGateRunStates.choices)
    clearedAt = serializers.CharField(allow_null=True)


class DRCommandSerializer(serializers.Serializer):
    """The command as a DR service fetches it (DRIM §9.2)."""

    protocolVersion = serializers.CharField()
    taskId = serializers.CharField()
    environmentId = serializers.CharField()
    operation = serializers.CharField()
    parameters = serializers.DictField()
    requestedBy = serializers.CharField()
    issuedAt = serializers.CharField()
    state = serializers.CharField()
    store = DRCommandStoreSerializer(required=False)
    manifest = serializers.DictField(required=False)
    gates = DRCommandGateSerializer(
        many=True,
        required=False,
        help_text="recover and validate: each gate of the operation that its "
        "manifest names, with its state now.",
    )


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
    environment = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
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
            "environment",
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
    verdict = serializers.ChoiceField(choices=enums.DRCheckVerdicts.choices)
    modeAchieved = serializers.CharField(required=False)


class DRValidationLevelSerializer(serializers.ModelSerializer):
    checks = DRValidationCheckSerializer(many=True, read_only=True)

    class Meta:
        model = models.DRValidationLevel
        fields = ("level", "verdict", "seconds", "checks")
        read_only_fields = fields


class DRValidationRunSerializer(serializers.HyperlinkedModelSerializer):
    environment = serializers.SlugRelatedField(slug_field="uuid", read_only=True)
    environment_name = serializers.ReadOnlyField(source="environment.name")
    customer_uuid = serializers.ReadOnlyField(source="environment.customer.uuid")
    customer_name = serializers.ReadOnlyField(source="environment.customer.name")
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
            "environment",
            "environment_name",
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
CREATES_STATUS_LINK = environment_permissions.declared(
    PermissionEnum.UPDATE_INFOSYSTEM, "environment"
)
# The longest a status link may live.
MAX_STATUS_LINK_DAYS = 366


class DRStatusLinkSerializer(serializers.HyperlinkedModelSerializer):
    environment = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.InfosystemEnvironment.objects.all()
    )
    environment_name = serializers.ReadOnlyField(source="environment.name")
    created_by_name = serializers.SerializerMethodField()
    is_active = serializers.BooleanField(read_only=True)

    class Meta:
        model = models.DRStatusLink
        fields = (
            "url",
            "uuid",
            "environment",
            "environment_name",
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
        if not environment_permissions.can(
            self.context["request"],
            PermissionEnum.UPDATE_INFOSYSTEM,
            attrs["environment"],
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
    verdict = serializers.ChoiceField(choices=enums.DRValidationVerdicts.choices)
    finished_at = serializers.DateTimeField(allow_null=True)


class DRPublicStatusSerializer(serializers.Serializer):
    """What a status link shows; nothing else of the infosystem."""

    environment_name = serializers.CharField()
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


class DRRecoveryStageSerializer(serializers.Serializer):
    key = serializers.CharField(
        help_text="transfer, restore, boot-<n>, checks, handover, or gate-<id>."
    )
    kind = serializers.ChoiceField(choices=enums.DRPlanRowTypes.choices)
    title = serializers.CharField()
    components = serializers.ListField(child=serializers.CharField())
    estimate_seconds = serializers.IntegerField()
    basis = serializers.ChoiceField(choices=[(b, b) for b in recovery.BASES])
    notes = serializers.ListField(child=serializers.CharField())
    gate = serializers.CharField(allow_null=True, help_text="A gate stage's gate id.")
    phase = serializers.ChoiceField(
        choices=[(p, p) for p in recovery.PHASES],
        allow_null=True,
        help_text="A boot stage's phase: infrastructure boots before the "
        "before-applications gates, applications after them. Null for other "
        "stages, and for every stage of a manifest whose components have no "
        "roles.",
    )


class DRRecoveryGapSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=[(k, k) for k in recovery.GAP_KINDS])
    subject = serializers.CharField(allow_blank=True)
    detail = serializers.CharField()


class DRRecoveryPlanSerializer(serializers.Serializer):
    # Serializer field name shadows DRF Field attribute.
    source = serializers.ChoiceField(  # ty: ignore[invalid-assignment]
        choices=[("package", "package"), ("manifest", "manifest")],
        help_text="package: the newest complete package's manifest; manifest: "
        "the infosystem as it is now, while there is no package.",
    )
    revision = serializers.CharField(allow_null=True)
    target = serializers.CharField(allow_blank=True)
    stages = DRRecoveryStageSerializer(many=True)
    estimate_seconds = serializers.IntegerField()
    rto_seconds = serializers.IntegerField(allow_null=True)
    within_rto = serializers.BooleanField(
        allow_null=True, help_text="Null when no RTO is declared."
    )
    gaps = DRRecoveryGapSerializer(many=True)
    errors = serializers.ListField(child=serializers.CharField())
    notes = serializers.ListField(
        child=serializers.CharField(),
        help_text="How the plan was derived, where it departs from the usual.",
    )


class DRPlanFindingSerializer(serializers.Serializer):
    code = serializers.ChoiceField(choices=[(c, c) for c in dr_plan.FINDING_CODES])
    severity = serializers.ChoiceField(choices=FindingSeverities.choices)
    message = serializers.CharField()
    gate = serializers.CharField(
        allow_null=True, help_text="The uuid of the gate it is about, if any."
    )


class DRPlanSlotSerializer(serializers.Serializer):
    """A place a gate may be added, in run order."""

    position = serializers.ChoiceField(choices=enums.DRGatePositions.choices)
    level = serializers.IntegerField(
        allow_null=True, help_text="before-level: the boot level."
    )
    after_key = serializers.CharField(
        allow_null=True,
        help_text="The key of the step the slot follows; null at the start.",
    )
    # Serializer field name shadows DRF Field attribute.
    label = serializers.CharField()  # ty: ignore[invalid-assignment]


# Who may add a gate: whoever may change the infosystem; an approval or a
# secret gate, only whoever may change the organization's infosystems.
# DRGateSerializer.validate checks it.
CREATES_GATE = environment_permissions.declared(
    PermissionEnum.UPDATE_INFOSYSTEM, "environment"
)
MAX_PEOPLE = 20
MIN_GATE_TIMEOUT = 60
MAX_GATE_TIMEOUT = 30 * 86400


# The gates whose requirements stand between a recovery and its data: only
# whoever may change the organization's infosystems adds, changes or removes
# them, so an infosystem's own managers cannot loosen them.
GUARDED_GATE_KINDS = (enums.DRGateKinds.APPROVAL, enums.DRGateKinds.SECRET)


def assert_may_change_gate_kinds(request, environment, kinds):
    if set(kinds) & set(GUARDED_GATE_KINDS) and not has_permission(
        request, PermissionEnum.UPDATE_INFOSYSTEM, environment.customer
    ):
        raise PermissionDenied(
            _(
                "Only whoever may change the organization's infosystems may "
                "change approval and secret gates."
            )
        )


def refuse_gate_change_during_recovery(environment):
    if gates.active_recovery_exists(environment):
        raise serializers.ValidationError(
            _("A recovery of the infosystem is under way: its gates stay as they are.")
        )


class DRGateSerializer(serializers.HyperlinkedModelSerializer):
    environment = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=models.InfosystemEnvironment.objects.all(),
        source="policy.environment",
    )
    environment_name = serializers.ReadOnlyField(source="policy.environment.name")
    timeout = DurationField(
        source="timeout_seconds",
        required=False,
        help_text='How long a recovery waits at the gate: "30m", "24h", "2d" or '
        "seconds; a day by default.",
    )
    timeout_seconds = serializers.IntegerField(read_only=True)

    class Meta:
        model = models.DRGate
        fields = (
            "url",
            "uuid",
            "environment",
            "environment_name",
            "operation",
            "position",
            "level",
            "is_enabled",
            "order",
            "kind",
            "title",
            "instructions",
            "approvals_required",
            "secret_names",
            "confirmations_required",
            "owner_role",
            "timeout",
            "timeout_seconds",
            "created",
            "modified",
        )
        read_only_fields = ("uuid", "created", "modified")
        extra_kwargs = {
            "url": {"lookup_field": "uuid", "view_name": "infosystem-dr-gate-detail"},
            "order": {"required": False},
        }

    def _value(self, attrs, name):
        if name in attrs:
            return attrs[name]
        if self.instance is not None:
            return getattr(self.instance, name)
        return cast(Field, models.DRGate._meta.get_field(name)).get_default()

    def validate(self, attrs):
        request = self.context["request"]
        environment = (attrs.get("policy") or {}).get("environment")
        if self.instance is not None:
            if environment and environment != self.instance.policy.environment:
                raise serializers.ValidationError(
                    {"environment": _("A gate stays with its infosystem.")}
                )
            environment = self.instance.policy.environment
            refuse_gate_change_during_recovery(environment)
        elif not environment_permissions.can(
            request, PermissionEnum.UPDATE_INFOSYSTEM, environment
        ):
            raise PermissionDenied()

        problem = gates.position_problem(
            self._value(attrs, "operation"),
            self._value(attrs, "position"),
            self._value(attrs, "level"),
        )
        if problem:
            raise serializers.ValidationError(problem)
        kind = self._value(attrs, "kind")
        kinds = {kind, self.instance.kind if self.instance else kind}
        assert_may_change_gate_kinds(request, environment, kinds)
        timeout = self._value(attrs, "timeout_seconds")
        if not timeout or not MIN_GATE_TIMEOUT <= timeout <= MAX_GATE_TIMEOUT:
            raise serializers.ValidationError(
                {"timeout": _("Between a minute and 30 days.")}
            )
        approvals = self._value(attrs, "approvals_required")
        confirmations = self._value(attrs, "confirmations_required")
        names = self._value(attrs, "secret_names") or []
        if kind == enums.DRGateKinds.APPROVAL:
            if not 1 <= approvals <= MAX_PEOPLE:
                raise serializers.ValidationError(
                    {"approvals_required": _("From 1 to %d.") % MAX_PEOPLE}
                )
            attrs["secret_names"] = []
        elif kind == enums.DRGateKinds.SECRET:
            if (
                not isinstance(names, list)
                or not names
                or not all(isinstance(n, str) and n for n in names)
                or len(set(names)) != len(names)
            ):
                raise serializers.ValidationError(
                    {"secret_names": _("The names of one or more secrets.")}
                )
            policy = models.DRPolicy.objects.filter(environment=environment).first()
            declared = {
                (secret or {}).get("name")
                for secret in (policy.secrets_required if policy else [])
            }
            unknown = sorted(set(names) - declared)
            if unknown:
                raise serializers.ValidationError(
                    {
                        "secret_names": _(
                            "Not among the secrets the DR policy requires: %s."
                        )
                        % ", ".join(unknown)
                    }
                )
            if not 1 <= confirmations <= MAX_PEOPLE:
                raise serializers.ValidationError(
                    {"confirmations_required": _("From 1 to %d.") % MAX_PEOPLE}
                )
        else:
            attrs["secret_names"] = []
            role = self._value(attrs, "owner_role")
            if role and not Role.objects.filter(name=role, is_active=True).exists():
                raise serializers.ValidationError(
                    {"owner_role": _("No active role of that name.")}
                )
        if kind != enums.DRGateKinds.MANUAL:
            attrs["owner_role"] = ""
        return attrs

    def create(self, validated_data):
        environment = validated_data.pop("policy")["environment"]
        policy, _created = models.DRPolicy.objects.get_or_create(
            environment=environment
        )
        if "order" not in validated_data:
            last = policy.gates.aggregate(last=Max("order"))["last"]
            validated_data["order"] = 0 if last is None else last + 1
        return models.DRGate.objects.create(policy=policy, **validated_data)

    def update(self, instance, validated_data):
        validated_data.pop("policy", None)
        return super().update(instance, validated_data)


# Who may reorder gates: whoever may change the infosystem.
# DRGateReorderSerializer.validate checks it.
REORDERS_GATES = CREATES_GATE


class DRGateReorderSerializer(serializers.Serializer):
    environment = serializers.SlugRelatedField(
        slug_field="uuid", queryset=models.InfosystemEnvironment.objects.all()
    )
    gates = serializers.ListField(
        child=serializers.UUIDField(),
        help_text="Every gate of the infosystem, in the order wanted.",
    )

    def validate(self, attrs):
        environment = attrs["environment"]
        if not environment_permissions.can(
            self.context["request"], PermissionEnum.UPDATE_INFOSYSTEM, environment
        ):
            raise PermissionDenied()
        refuse_gate_change_during_recovery(environment)
        wanted = [value.hex for value in attrs["gates"]]
        existing = {
            gate.uuid.hex: gate
            for gate in models.DRGate.objects.filter(policy__environment=environment)
        }
        if len(set(wanted)) != len(wanted) or set(wanted) != set(existing):
            raise serializers.ValidationError(
                {"gates": _("List every gate of the infosystem once.")}
            )
        attrs["ordered"] = [existing[value] for value in wanted]
        return attrs


class StrictSerializer(serializers.Serializer):
    """Refuses fields it does not declare, so nothing else, a secret's value
    least of all, is taken in by mistake."""

    def validate(self, attrs):
        unknown = set(self.initial_data) - set(self.fields)
        if unknown:
            raise serializers.ValidationError(
                {
                    name: _("Not a field of this request; nothing else is accepted.")
                    for name in sorted(unknown)
                }
            )
        return attrs


class DRGateApproveSerializer(StrictSerializer):
    gate = serializers.UUIDField(help_text="The gate's uuid, its id in the manifest.")
    comment = serializers.CharField(required=False, allow_blank=True, max_length=2000)


class DRGateConfirmSerializer(StrictSerializer):
    """A custodian confirming they supplied a secret on the target. The
    secret's value never comes here."""

    gate = serializers.UUIDField(help_text="The gate's uuid, its id in the manifest.")
    secret_name = serializers.CharField(max_length=255)


class DRGateCompleteSerializer(DRGateApproveSerializer):
    pass


class DRPlanRowSerializer(serializers.Serializer):
    """A step of the operation or a gate between steps, in run order."""

    type = serializers.ChoiceField(choices=enums.DRPlanRowTypes.choices)
    key = serializers.CharField(
        help_text="A step's key (freeze, capture, transfer, restore, boot-<n>, "
        "checks, switchover, handover, teardown, decommission) or gate:<uuid>."
    )
    stage = serializers.ChoiceField(choices=[(s, s) for s in dr_plan.STAGES])
    title = serializers.CharField()
    level = serializers.IntegerField(
        allow_null=True,
        help_text="A boot step's level in the dependency DAG; a before-level "
        "gate's level.",
    )
    phase = serializers.ChoiceField(
        choices=[(p, p) for p in recovery.PHASES],
        allow_null=True,
        help_text="A boot step's phase; null without component roles.",
    )
    components = serializers.ListField(child=serializers.CharField())
    estimate_seconds = serializers.IntegerField(
        allow_null=True, help_text="A step's estimate; null when unknown and for gates."
    )
    gate = DRGateSerializer(
        allow_null=True, help_text="A gate row's gate; null for a step."
    )


class DRPlanSerializer(serializers.Serializer):
    """The plan of a recover, validate or failback operation: its steps and
    gates in run order, where a gate may be added, and what stands in the
    way."""

    operation = serializers.ChoiceField(choices=enums.DRGateOperations.choices)
    available = serializers.BooleanField(
        help_text="Whether the operation can be requested now."
    )
    unavailable_reason = serializers.CharField(
        allow_blank=True, help_text="Why not, when it cannot."
    )
    rto_seconds = serializers.IntegerField(allow_null=True)
    total_seconds = serializers.IntegerField(
        allow_null=True,
        help_text="The sum of the steps' known estimates; gates are left out.",
    )
    rows = DRPlanRowSerializer(many=True)
    slots = DRPlanSlotSerializer(many=True)
    findings = DRPlanFindingSerializer(many=True)


class DRPlanQuerySerializer(serializers.Serializer):
    operation = serializers.ChoiceField(
        choices=enums.DRGateOperations.choices,
        default=enums.DRGateOperations.RECOVER,
    )
