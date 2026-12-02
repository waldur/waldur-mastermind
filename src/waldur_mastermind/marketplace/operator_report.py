import logging

from django.template.loader import render_to_string

from waldur_core.structure.operator_report import (
    BaseOperatorReportSection,
    OperatorReportSectionData,
    ReportAttachment,
    register_section,
)
from waldur_mastermind.marketplace.enums import OrderStates
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import utils as orders_utils

logger = logging.getLogger(__name__)

# How a row's purchase order reaches the reader.
ATTACHED = "attached"
TOO_LARGE = "too_large"
MISSING = "missing"


def read_purchase_order(order, max_attachment_bytes):
    """``(status, content)`` of the order's document. A file gone from
    storage reads as empty (DatabaseStorage) or raises (file storage); either
    way it is reported as missing, not attached as an empty PDF."""
    try:
        size = order.attachment.size
        if size > max_attachment_bytes:
            return TOO_LARGE, None
        content = b""
        if size:
            with order.attachment.open("rb") as f:
                content = f.read()
    except OSError:
        content = b""
    if not content:
        logger.warning(
            "Purchase order %s of order %s is missing from storage, so the "
            "operator report lists it without attaching it.",
            order.attachment.name,
            order.uuid.hex,
        )
        return MISSING, None
    return ATTACHED, content


def purchase_order_filename(order):
    return f"{order.created:%Y-%m-%d}_{order.project.slug}_{order.uuid.hex[:8]}.pdf"


class PurchaseOrdersSection(BaseOperatorReportSection):
    """Orders approved during the period that carry a purchase order document.

    An order is taken by its approval: until then its purchase order can still
    be uploaded, replaced or removed, and after it the document is final.
    """

    section_key = "purchase_orders"
    section_title = "Purchase orders"
    order = 10

    def get_section_data(self, period_start, period_end, max_attachment_bytes):
        orders = (
            orders_models.Order.objects.filter(
                offering__plugin_options__include_purchase_orders_in_operator_report=True,
                approved_at__gte=period_start,
                approved_at__lt=period_end,
            )
            .exclude(attachment="")
            .exclude(attachment__isnull=True)
            .exclude(state__in=[OrderStates.REJECTED, OrderStates.CANCELED])
            .select_related("project__customer", "offering", "plan", "created_by")
            .order_by("approved_at")
        )
        if not orders:
            return None

        rows = []
        attachments = []
        for order in orders:
            filename = purchase_order_filename(order)
            status, content = read_purchase_order(order, max_attachment_bytes)
            if status == ATTACHED:
                attachments.append(
                    ReportAttachment(
                        filename=filename,
                        content=content,
                        mimetype="application/pdf",
                        row_label=f"{order.project.customer.name} / "
                        f"{order.project.name} / {order.offering.name}",
                    )
                )
            rows.append(
                {
                    "order": order,
                    "state": order.get_state_display(),
                    "type": order.get_type_display(),
                    "url": orders_utils.get_order_url(order),
                    "filename": filename,
                    "attached": status == ATTACHED,
                    "missing": status == MISSING,
                }
            )

        context = {"rows": rows}
        return OperatorReportSectionData(
            key=self.section_key,
            title=self.section_title,
            text=render_to_string(
                "marketplace/operator_report_purchase_orders.txt", context
            ),
            html=render_to_string(
                "marketplace/operator_report_purchase_orders.html", context
            ),
            attachments=attachments,
        )


register_section(PurchaseOrdersSection)
