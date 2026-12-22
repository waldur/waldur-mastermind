from django.contrib.admin.filters import (
    RelatedOnlyFieldListFilter,
)


class RelatedOnlyDropdownFilter(RelatedOnlyFieldListFilter):
    template = "admin/core/dropdown_filter.html"
