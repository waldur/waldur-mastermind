import logging
from collections import defaultdict

from django.contrib.contenttypes.models import ContentType
from rest_framework import serializers

from waldur_core.core import contributions
from waldur_mastermind.marketplace.plugin_options import serializer_from_options
from waldur_mastermind.support import models as support_models

from .options import SupportPluginOptions, SupportSecretOptions

logger = logging.getLogger(__name__)


class IssueReferenceSerializer(serializers.Serializer):
    key = serializers.CharField(read_only=True)
    uuid = serializers.CharField(read_only=True)


def load_order_issues(orders, ctx) -> dict[int, dict[str, str]]:
    """The support issue of each order of a page, in one query."""
    by_order = defaultdict(list)
    if orders:
        for issue in support_models.Issue.objects.filter(
            resource_content_type=ContentType.objects.get_for_model(orders[0]),
            resource_object_id__in=[order.pk for order in orders],
        ):
            by_order[issue.resource_object_id].append(issue)
    references = {}
    for order in orders:
        issues = by_order.get(order.pk)
        if not issues:
            continue
        if len(issues) > 1:
            logger.error(
                "Order has %s instead of 1 issues connected. Unable to select. Order UUID: %s",
                len(issues),
                order.uuid.hex,
            )
        references[order.pk] = {"key": issues[0].key, "uuid": issues[0].uuid.hex}
    return references


# The support issue an order of a request-based offering was filed as.
ORDER_ISSUE = contributions.Contribution(
    key="marketplace_support.order_issue",
    load=load_order_issues,
    fields={
        "issue": contributions.Projection(
            contributions.ValueField(schema=IssueReferenceSerializer(allow_null=True))
        )
    },
)


SupportPluginOptionsSerializer = serializer_from_options(
    SupportPluginOptions,
    "SupportPluginOptionsSerializer",
    module=__name__,
)


SupportSecretOptionsSerializer = serializer_from_options(
    SupportSecretOptions,
    "SupportSecretOptionsSerializer",
    module=__name__,
)
