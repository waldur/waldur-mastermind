from django.conf import settings
from django.db import models
from model_utils.models import TimeStampedModel

from waldur_core.core import models as core_models
from waldur_openstack import models as openstack_models


class InstanceMetricSample(models.Model):
    """What the last metrics poll read from an instance's hypervisor counters.

    Nova gives running totals: the CPU time of the server's process and, per
    disk and port, the bytes and requests since it was attached or the process
    started. Each poll counts what they added since this one, device by
    device, so that a device coming or going doesn't count the others again.
    The CPU time and the poll time together also give the utilization over
    the interval.
    """

    instance = models.OneToOneField(
        openstack_models.Instance,
        on_delete=models.CASCADE,
        related_name="metric_sample",
    )
    sampled_at = models.DateTimeField()
    cpu_time = models.DecimalField(
        max_digits=20, decimal_places=6, help_text="Seconds."
    )
    counters = models.JSONField(
        default=dict,
        help_text="Each port's and disk's counters as last read, by device.",
    )

    def __str__(self):
        return f"{self.instance} @ {self.sampled_at}"


class InstanceMetricSchedule(TimeStampedModel):
    """Faster polling someone who manages an instance asked for, for a while.

    Polling every instance often costs Nova API calls and stored points, so the
    offering's interval is slow; this lets one instance be watched closely
    while it matters, and lapses on its own.
    """

    instance = models.OneToOneField(
        openstack_models.Instance,
        on_delete=models.CASCADE,
        related_name="metric_schedule",
    )
    interval = models.PositiveIntegerField(help_text="Minutes.")
    until = models.DateTimeField()
    requested_by = models.ForeignKey["core_models.User | None"](
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    def __str__(self):
        return f"{self.instance} every {self.interval} min until {self.until}"


class TenantServerSnapshot(models.Model):
    """Each server's last-change time in a tenant, as the last billing poll read it.

    Used when an offering does not bill stopped servers. A poll bills the
    interval since the previous one at what it reads, so a server read as
    stopped now may have run for most of that interval. It is left out only if
    its last-change time is the same as the previous poll read: Nova moves it on
    every start, stop, suspend or resume, and comparing Nova's value with
    Nova's value needs no clock, so skew between Nova and Waldur cannot matter.
    """

    tenant = models.OneToOneField(
        openstack_models.Tenant,
        on_delete=models.CASCADE,
        related_name="server_snapshot",
    )
    taken_at = models.DateTimeField()
    servers = models.JSONField(
        default=dict,
        help_text="Nova's `updated` value of each server, by server ID.",
    )

    def __str__(self):
        return f"{self.tenant} @ {self.taken_at}"


class ServerComponentUsage(core_models.UuidMixin):
    """What one server added to a tenant's usage of a PCI device model in a month.

    A tenant is billed for the devices of all its servers in one invoice line.
    Each poll splits what it added to that line between the servers holding the
    devices, so the rows add up to the line. There is no link to the instance:
    a server deleted during the month still has to be shown on the invoice.
    """

    component_usage = models.ForeignKey(
        "marketplace.ComponentUsage",
        on_delete=models.CASCADE,
        related_name="server_usages",
    )
    server_id = models.CharField(max_length=255, help_text="Server ID in Nova.")
    server_name = models.CharField(
        max_length=255, help_text="Name of the server when it was last billed."
    )
    usage = models.DecimalField(default=0, decimal_places=6, max_digits=20)

    class Permissions:
        customer_path = [
            "component_usage__resource__project__customer",
            "component_usage__resource__offering__customer",
        ]
        project_path = "component_usage__resource__project"

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["component_usage", "server_id"],
                name="unique_server_component_usage",
            )
        ]

    def __str__(self):
        return f"{self.server_name}: {self.usage}"
