"""Who may read the cost limit in a resource's flag attribution.

``flag_attribution`` entries tell every reader of the resource which policy
holds a flag. A cost policy's entry also has the policy's ``limit_cost``, which
follows the policy API: a project policy is read by those who see the project's
costs, an organization's by the roles on it, and an offering's by the provider.
"""

from functools import cached_property

from waldur_core.structure.managers import (
    get_connected_customers,
    get_projects_with_visible_billing,
)
from waldur_mastermind.marketplace.resources.flag_attribution import ATTRIBUTION_KEY

LIMIT_KEY = "limit_cost"
PROJECT_POLICY = "ProjectEstimatedCostPolicy"
CUSTOMER_POLICY = "CustomerEstimatedCostPolicy"
OFFERING_POLICY = "OfferingEstimatedCostPolicy"


def _is_readable(entry, readable) -> bool:
    # A stored value may be anything, so also something a set cannot look up.
    policy_class = entry.get("policy_class")
    return isinstance(policy_class, str) and policy_class in readable


def without_limits(attributes, readable=frozenset()):
    """``attributes`` with no limit in the entries, except in those of the
    policy classes in ``readable``. The input is not changed."""
    entries = attributes.get(ATTRIBUTION_KEY) if isinstance(attributes, dict) else None
    if not isinstance(entries, dict):
        return attributes
    redacted = {
        field: {key: value for key, value in entry.items() if key != LIMIT_KEY}
        for field, entry in entries.items()
        if isinstance(entry, dict)
        and LIMIT_KEY in entry
        and not _is_readable(entry, readable)
    }
    if not redacted:
        return attributes
    return {**attributes, ATTRIBUTION_KEY: {**entries, **redacted}}


class AttributedLimitReader:
    """What one user may read, looked up once for any number of resources."""

    def __init__(self, user):
        self.user = user

    @cached_property
    def _customer_ids(self) -> set[int]:
        return set(get_connected_customers(self.user))

    @cached_property
    def _project_ids(self) -> set[int]:
        return set(get_projects_with_visible_billing(self.user))

    def readable_classes(self, resource) -> set[str]:
        user = self.user
        if not user or not user.is_authenticated:
            return set()
        if user.is_staff or user.is_support:
            return {PROJECT_POLICY, CUSTOMER_POLICY, OFFERING_POLICY}
        readable = set()
        if resource.project.customer_id in self._customer_ids:
            readable |= {PROJECT_POLICY, CUSTOMER_POLICY}
        elif resource.project_id in self._project_ids:
            readable.add(PROJECT_POLICY)
        if resource.offering.customer_id in self._customer_ids:
            readable.add(OFFERING_POLICY)
        return readable

    def redact(self, resource, attributes):
        """``attributes`` of ``resource`` as the user may read them."""
        if without_limits(attributes) is attributes:
            return attributes
        return without_limits(attributes, self.readable_classes(resource))
