"""Helpers the marketplace's domains share and no domain owns.

Part of the marketplace kernel: it imports no domain. Component limits are in
``catalog.limits`` and ``resources.limits``.
"""

import datetime
import logging
from functools import lru_cache
from typing import cast

from django.urls import URLResolver, get_resolver
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.marketplace.enums import (  # noqa: F401
    UsernameGenerationPolicy,
)
from waldur_mastermind.marketplace.shared.fields import (  # noqa: F401
    narrow_limit_value,
)

logger = logging.getLogger(__name__)


def parse_date(date_str: str | int | None) -> datetime.date | None:
    if not isinstance(date_str, str):
        return None
    try:
        return datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise serializers.ValidationError(
            {"end_date": _("Invalid date format. Use YYYY-MM-DD.")}
        )


def get_viewset_from_basename(basename):
    """
    Resolve a router basename to its viewset class
    """
    resolver = get_resolver()

    # DRF router creates URLs with basename + action suffix
    # We'll look for the list action
    url_name = f"{basename}-list"

    # Get the URL pattern
    for pattern in resolver.url_patterns:
        if hasattr(pattern, "name") and pattern.name == url_name:
            # DRF sets the class on the view function.
            return pattern.callback.cls  # ty: ignore[missing-attribute]

    # If not found directly, search in included patterns
    for pattern in resolver.url_patterns:
        if hasattr(pattern, "url_patterns"):
            for sub_pattern in cast(URLResolver, pattern).url_patterns:
                if hasattr(sub_pattern, "name") and sub_pattern.name == url_name:
                    # DRF sets the ViewSet class on the view callback.
                    return sub_pattern.callback.cls  # ty: ignore[missing-attribute]

    return None


@lru_cache(maxsize=1)
def get_model_serializer(model: type):
    """
    Retrieve the serializer class associated with a model's viewset.

    This function resolves a model's URL basename to its corresponding DRF viewset
    and returns the serializer class used by that viewset.

    Args:
        model (Type): A model class that implements `get_url_name()` method,
                     which returns the DRF router basename for the model.

    Returns:
        Type[serializers.Serializer] | None: The serializer class associated with
                                             the model's viewset, or None if:
                                             - The model doesn't have get_url_name()
                                             - No viewset is registered for the basename
                                             - The viewset doesn't have serializer_class

    Example:
        >>> from waldur_openstack.models import Instance
        >>> serializer = get_model_serializer(Instance)
        >>> print(serializer)
        <class 'waldur_openstack.serializers.OpenStackInstanceSerializer'>

    Note:
        This function only retrieves the static `serializer_class` attribute.
        If the viewset uses dynamic serializer selection via `get_serializer_class()`,
        this function will return the default serializer class or None.
    """

    try:
        # A model without one is caught below.
        base_url = model.get_url_name()  # ty: ignore[missing-attribute]
        view = get_viewset_from_basename(base_url)
        return getattr(view, "serializer_class", None)
    except (AttributeError, KeyError, TypeError):
        logger.debug("Unable to resolve model serializer %s", model)
        return None
