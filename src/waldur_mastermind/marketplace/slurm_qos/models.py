from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from model_utils.models import TimeStampedModel

from waldur_core.core import models as core_models

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager


class OfferingPartition(core_models.UuidMixin, TimeStampedModel):
    """
    SLURM partition configuration for offerings.

    Stores SLURM partition information when an offering represents a SLURM cluster.
    Maps to SLURM partition_info_t struct fields.
    """

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        qos_options: RelatedManager["SlurmPartitionQoS"]

    offering = models.ForeignKey(
        "marketplace.Offering", on_delete=models.CASCADE, related_name="partitions"
    )

    # Basic partition info
    partition_name = models.CharField(
        max_length=255, help_text=_("Name of the SLURM partition")
    )

    # CPU configuration
    cpu_bind = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=_("Default task binding policy (SLURM cpu_bind)"),
    )
    def_cpu_per_gpu = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Default CPUs allocated per GPU")
    )
    max_cpus_per_node = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Maximum allocated CPUs per node")
    )
    max_cpus_per_socket = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Maximum allocated CPUs per socket")
    )

    # Memory configuration (in MB)
    def_mem_per_cpu = models.PositiveBigIntegerField(
        null=True, blank=True, help_text=_("Default memory per CPU in MB")
    )
    def_mem_per_gpu = models.PositiveBigIntegerField(
        null=True, blank=True, help_text=_("Default memory per GPU in MB")
    )
    def_mem_per_node = models.PositiveBigIntegerField(
        null=True, blank=True, help_text=_("Default memory per node in MB")
    )
    max_mem_per_cpu = models.PositiveBigIntegerField(
        null=True, blank=True, help_text=_("Maximum memory per CPU in MB")
    )
    max_mem_per_node = models.PositiveBigIntegerField(
        null=True, blank=True, help_text=_("Maximum memory per node in MB")
    )

    # Time limits (in minutes)
    default_time = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Default time limit in minutes")
    )
    max_time = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Maximum time limit in minutes")
    )
    grace_time = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Preemption grace time in seconds")
    )

    # Node configuration
    max_nodes = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Maximum nodes per job")
    )
    min_nodes = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Minimum nodes per job")
    )

    # Resource exclusivity
    exclusive_topo = models.BooleanField(
        default=False, help_text=_("Exclusive topology access required")
    )
    exclusive_user = models.BooleanField(
        default=False, help_text=_("Exclusive user access required")
    )

    # Architecture
    cpu_arch = models.CharField(
        max_length=100,
        blank=True,
        help_text=_("CPU architecture of the partition (e.g., x86_64/amd/zen3)"),
    )
    gpu_arch = models.CharField(
        max_length=100,
        blank=True,
        help_text=_(
            "GPU architecture of the partition (e.g., nvidia/cc90, amd/gfx90a)"
        ),
    )

    # Scheduling configuration
    priority_tier = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text=_("Priority tier for scheduling and preemption"),
    )
    qos = models.CharField(
        max_length=255, blank=True, help_text=_("Quality of Service (QOS) name")
    )
    req_resv = models.BooleanField(
        default=False, help_text=_("Require reservation for job allocation")
    )

    class Meta:
        app_label = "marketplace"
        unique_together = ("offering", "partition_name")
        indexes = [
            models.Index(fields=["offering", "partition_name"]),
            models.Index(fields=["priority_tier"]),
        ]

    def __str__(self):
        return f"{self.offering.name} - {self.partition_name}"


# QoS names that are all digits collide with SLURM's numeric QoS id namespace
# and can be mis-resolved by name-or-id lookups; reject them.
NonNumericQoSNameValidator = RegexValidator(
    regex=r"^\d+$",
    inverse_match=True,
    message=_("QoS name cannot consist only of digits."),
)

# SLURM TRES strings: comma-separated <tres>=<count> pairs, where <tres> is a
# type[/name] or a numeric TRES id, e.g. "cpu=512,mem=64G,gres/gpu:a100=8" or
# "4=4320". Mirrors what sacctmgr's slurmdb_format_tres_str accepts, minus its
# silent coercions (a missing or non-numeric count becomes 0 there). Blank
# means unset.
_TRES_PAIR = r"([A-Za-z][\w/:.@-]*|[1-9]\d*)=\d+[KMGTPkmgtp]?"
TRESStringValidator = RegexValidator(
    regex=rf"^{_TRES_PAIR}(,{_TRES_PAIR})*$",
    message=_(
        "Enter comma-separated TRES limits such as 'cpu=512,mem=64G,gres/gpu=8'."
    ),
)


class SlurmOfferingQoS(core_models.UuidMixin, TimeStampedModel):
    """
    Quality of Service profile for a SLURM offering.

    Cluster-scoped named entity carrying QoS-level limits, mirroring SLURM's
    slurmdb_qos_rec_t. Not owned by a partition; partitions reference it via
    the ``SlurmPartitionQoS`` allow-list gate (SLURM AllowQos).
    """

    offering = models.ForeignKey(
        "marketplace.Offering", on_delete=models.CASCADE, related_name="qos_profiles"
    )
    name = models.CharField(
        max_length=255,
        validators=[NonNumericQoSNameValidator],
        help_text=_("Name of the SLURM QOS."),
    )
    description = models.CharField(max_length=255, blank=True)

    # Limit fields (mirror slurmdb_qos_rec_t; nullable = unset).
    max_nodes = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Maximum nodes per job")
    )
    min_nodes = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Minimum nodes per job")
    )
    default_time = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Default time limit in minutes")
    )
    max_time = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Maximum wall time in minutes")
    )
    grace_time = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Preemption grace time in seconds")
    )
    priority = models.PositiveIntegerField(
        null=True, blank=True, help_text=_("Scheduling priority")
    )
    grp_tres = models.CharField(
        max_length=255,
        blank=True,
        validators=[TRESStringValidator],
        help_text=_("Aggregate TRES the QOS may allocate at once (GrpTRES)"),
    )
    max_tres_per_job = models.CharField(
        max_length=255,
        blank=True,
        validators=[TRESStringValidator],
        help_text=_("Max TRES per job (MaxTRESPerJob)"),
    )
    max_tres_per_node = models.CharField(
        max_length=255,
        blank=True,
        validators=[TRESStringValidator],
        help_text=_("Max TRES per node (MaxTRESPerNode)"),
    )
    max_tres_per_user = models.CharField(
        max_length=255,
        blank=True,
        validators=[TRESStringValidator],
        help_text=_("Max TRES per user (MaxTRESPerUser)"),
    )
    min_tres_per_job = models.CharField(
        max_length=255,
        blank=True,
        validators=[TRESStringValidator],
        help_text=_("Min TRES per job (MinTRESPerJob)"),
    )
    max_tres_mins_per_job = models.CharField(
        max_length=255,
        blank=True,
        validators=[TRESStringValidator],
        help_text=_("Max TRES-minutes per job (MaxTRESMinsPerJob)"),
    )
    flags = models.CharField(
        max_length=255,
        blank=True,
        help_text=_("Comma-separated QOS flags (e.g. DenyOnLimit, OverPartQOS)"),
    )

    class Meta:
        app_label = "marketplace"
        unique_together = ("offering", "name")
        indexes = [models.Index(fields=["offering", "name"])]

    def __str__(self):
        return f"{self.offering.name} - {self.name}"


class SlurmPartitionQoS(core_models.UuidMixin, TimeStampedModel):
    """
    Allow-list link between a partition and a QoS (SLURM AllowQos gate).

    A partition with no ``SlurmPartitionQoS`` rows permits all of the
    offering's QoS (SLURM AllowQos=ALL). ``is_default`` seeds the association
    DefaultQOS; its absence models a mandatory ``--qos``.
    """

    partition = models.ForeignKey(
        OfferingPartition, on_delete=models.CASCADE, related_name="qos_options"
    )
    qos = models.ForeignKey(
        SlurmOfferingQoS, on_delete=models.CASCADE, related_name="partition_links"
    )
    is_default = models.BooleanField(
        default=False,
        help_text=_("Default QOS for this partition (seeds SLURM DefaultQOS)."),
    )

    def clean(self):
        super().clean()
        # The partition and the QoS must belong to the same offering. Enforced
        # at DB level by a trigger (see migration), mirrored here for a clean
        # ValidationError on the ORM/full_clean path.
        if (
            self.partition_id
            and self.qos_id
            and (self.partition.offering_id != self.qos.offering_id)
        ):
            raise ValidationError(
                _("Partition and QoS must belong to the same offering.")
            )

    class Meta:
        app_label = "marketplace"
        unique_together = ("partition", "qos")
        constraints = [
            models.UniqueConstraint(
                fields=["partition"],
                condition=Q(is_default=True),
                name="unique_default_qos_per_partition",
            )
        ]

    def __str__(self):
        return f"{self.partition.partition_name} - {self.qos.name}"
