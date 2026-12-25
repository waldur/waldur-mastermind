"""Public API extension targets for ``waldur_mastermind.marketplace.resources``.

Downstream apps import serializer and filterset targets from here when
registering ``waldur_core.core.contributions`` and
``waldur_core.core.filter_contributions`` so they depend on resources' public
surface rather than its internal ``serializers`` and ``filters`` modules.
"""

from waldur_mastermind.marketplace.resources.filters import ResourceFilter
from waldur_mastermind.marketplace.resources.serializers import ResourceSerializer

__all__ = ["ResourceFilter", "ResourceSerializer"]
