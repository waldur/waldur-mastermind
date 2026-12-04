from decimal import Decimal

from django.core.management.base import BaseCommand

from waldur_mastermind.invoices.billing_limit import (
    LimitPeriodProcessor,
    signed_limit_quantity,
)
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_TENANT_OFFERING,
    SLURM_OFFERING,
    BillingTypes,
    LimitPeriods,
    ResourceStates,
)
from waldur_mastermind.marketplace.pricing.conversion import convert_quantity
from waldur_mastermind.marketplace.resources.models import Resource

# The offering types whose limits convert_quantity converts before billing.
CONVERTED_OFFERING_TYPES = (OPENSTACK_TENANT_OFFERING, SLURM_OFFERING)

RAW_LIMIT_BILLED = "raw limit billed"
REFUND_BY_HAND = "raw limit billed, terminated: refund by hand"
OTHER_CAUSE = "other cause, check by hand"

# A resource in these states never has its limits changed again, so billing
# never credits it.
ENDED_STATES = (ResourceStates.TERMINATING, ResourceStates.TERMINATED)


def _fmt(value, sign=""):
    # InvoiceItem.quantity carries ten decimal places; print 20470, not
    # 20470.0000000000 (and not normalize()'s 2.047E+4 either).
    return format(Decimal(value).normalize(), f"{sign}f")


class Command(BaseCommand):
    help = (
        "Find the resources whose next limit change will be credited a large "
        "amount. A TOTAL-period limit change on an OpenStack tenant or SLURM "
        "offering used to be billed on the raw new limit (MB, minutes) against "
        "the converted first charge (GB, hours), which left the billed total "
        "equal to the raw limit. Billing now compares converted limits, so the "
        "next limit change of such a resource -- to any component, by an order, "
        "set_limits or a backend sync -- credits the whole excess. Those are "
        "marked [raw limit billed], with that credit. A terminated resource "
        "never changes its limits again, so it is never credited: those are "
        "marked for a refund by hand. Any other difference between the billed "
        "total and the converted limit is listed too, marked for a check by "
        "hand. Only the components the current plan bills as TOTAL limits are "
        "checked, which are the ones a limit change bills. Read-only: nothing "
        "is changed."
    )

    def handle(self, *args, **options):
        resources = (
            Resource.objects.filter(
                offering__type__in=CONVERTED_OFFERING_TYPES, plan__isnull=False
            )
            .select_related("offering", "plan", "project__customer")
            .order_by("id")
        )
        found = {RAW_LIMIT_BILLED: 0, REFUND_BY_HAND: 0, OTHER_CAUSE: 0}
        for resource in resources.iterator():
            resolved = billing_mode.resolve_for_resource(resource)
            for component_type, effective in sorted(resolved.components.items()):
                if (
                    effective.billing_type != BillingTypes.LIMIT
                    or effective.limit_period != LimitPeriods.TOTAL
                ):
                    continue
                cause = self._report(resource, component_type)
                if cause:
                    found[cause] += 1

        if not any(found.values()):
            self.stdout.write("No TOTAL-period limit billed off its converted limit.")
            return
        self.stdout.write(
            f"{found[RAW_LIMIT_BILLED]} live resource component(s) billed on the "
            "raw limit; their resource's next limit change credits the excess."
        )
        self.stdout.write(
            f"{found[REFUND_BY_HAND]} terminated resource component(s) billed on "
            "the raw limit; never credited automatically, refund by hand."
        )
        self.stdout.write(
            f"{found[OTHER_CAUSE]} resource component(s) billed off their "
            "converted limit for another reason."
        )

    def _report(self, resource, component_type):
        items = LimitPeriodProcessor.billed_total_items(resource, component_type)
        if not items:
            return None
        limit = resource.limits.get(component_type, 0)
        if limit == -1:
            # Unlimited is never billed as a quantity, and a change to it is
            # not billed either; a change from it is billed against the total.
            # Before this fix a change to unlimited credited the total plus
            # one, so such a resource is not left billed on a raw limit.
            return None
        expected = (
            Decimal(
                str(convert_quantity(limit, resource.offering.type, component_type))
            )
            if limit
            else Decimal(0)
        )
        billed = sum((signed_limit_quantity(item) for item in items), Decimal(0))
        if billed == expected:
            return None

        # A change billed on the raw limit leaves the billed total equal to it,
        # and every later change, raw against raw, keeps it there. Any other
        # mismatch has another cause, such as a change made while the resource
        # was not OK, which billing skips.
        excess = _fmt(billed - expected)
        if billed != Decimal(str(limit)):
            cause = OTHER_CAUSE
            consequence = ""
        elif resource.state in ENDED_STATES:
            cause = REFUND_BY_HAND
            consequence = f", never credited: refund {excess} by hand"
        elif resource.state == ResourceStates.OK:
            cause = RAW_LIMIT_BILLED
            consequence = f", next limit change credits {excess}"
        else:
            # Billing skips a change while the resource is not OK.
            cause = RAW_LIMIT_BILLED
            consequence = f", first limit change once OK credits {excess}"
        self.stdout.write(
            f"{resource.uuid.hex} {resource.project.customer.name} / {resource.name} "
            f"({resource.get_state_display()}) {component_type}: limit {limit} "
            f"(bills as {_fmt(expected)}), billed {_fmt(billed)}, "
            f"excess {excess}{consequence} [{cause}]"
        )
        for item in items:
            invoice = item.invoice
            self.stdout.write(
                f"    {item.uuid.hex} {invoice.year}-{invoice.month:02d} "
                f"{invoice.state} {_fmt(signed_limit_quantity(item), '+')}"
            )
        return cause
