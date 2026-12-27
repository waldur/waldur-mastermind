from typing import TYPE_CHECKING

import django_filters
from django.contrib.contenttypes.models import ContentType

from waldur_core.core import filters as core_filters
from waldur_core.structure.filters import NameFilterSet
from waldur_core.structure.models import Project

from . import models, scopes

if TYPE_CHECKING:
    from rest_framework.request import Request


class MatrixRoomFilter(django_filters.FilterSet):
    if TYPE_CHECKING:
        # Only views build it, and they pass theirs; FilterSet.request is typed as HttpRequest | None.
        request: Request  # ty: ignore[incompatible-mutable-override]

    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail",
        method="filter_by_project_uuid",
        label="Project UUID",
    )
    state = django_filters.ChoiceFilter(choices=models.RoomStates.choices)
    scope_type = django_filters.CharFilter(
        method="filter_by_scope_type",
        label="Kind of room, such as project or step_discussion",
    )
    member = django_filters.BooleanFilter(
        method="filter_by_member",
        label="Only rooms the current user is a member of",
    )

    class Meta:
        model = models.MatrixRoom
        fields = []

    def filter_by_project_uuid(self, queryset, name, value):
        ct = ContentType.objects.get_for_model(Project)
        return queryset.filter(
            content_type=ct,
            object_id__in=Project.objects.filter(uuid=value).values_list(
                "id", flat=True
            ),
        )

    def filter_by_scope_type(self, queryset, name, value):
        return queryset.filter(content_type__in=scopes.content_types_of_kind(value))

    def filter_by_member(self, queryset, name, value):
        # Used by the user-facing chat list to show only conversations the
        # caller belongs to. The admin room view omits the param and keeps
        # seeing every room.
        if not value:
            return queryset
        user = self.request.user
        if not user.is_authenticated:
            return queryset.none()
        return queryset.filter(
            members__user=user,
            members__membership_state__in=[
                models.MembershipStates.INVITED,
                models.MembershipStates.JOINED,
            ],
        )


class EligibleProjectFilter(NameFilterSet):
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="customer__uuid",
        label="Customer UUID",
    )


class MatrixHistoryExportFilter(django_filters.FilterSet):
    room_uuid = core_filters.RelatedUUIDFilter(
        view_name="matrix-room-detail",
        field_name="room__uuid",
        label="Room UUID",
    )
    state = django_filters.ChoiceFilter(choices=models.ExportStates.choices)
    export_type = django_filters.ChoiceFilter(choices=models.ExportTypes.choices)

    class Meta:
        model = models.MatrixHistoryExport
        fields = []
