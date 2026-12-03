"""What other domains load with an offering's details.

An offering's detail serializers show data other domains own, filled in
through ``pre_serializer_fields`` (``slurm_qos``'s partitions and QoS
profiles, for one). Loading that data row by row would cost queries per
offering, so the owning domain registers here a function that adds its
prefetches to the detail queryset, from ``MarketplaceConfig.ready()``, and
catalog's offering views apply every registered one. catalog names none of
those relations itself.
"""

from collections.abc import Callable

_loaders: list[Callable] = []


def register(loader: Callable) -> None:
    """Register ``loader(queryset) -> queryset``, applied to the queryset of
    an offering detail request."""
    _loaders.append(loader)


def apply(queryset):
    for loader in _loaders:
        queryset = loader(queryset)
    return queryset
