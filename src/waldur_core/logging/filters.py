import django_filters
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.db.models.fields.json import KT
from django.utils.choices import BaseChoiceIterator
from django.utils.functional import lazy
from django.utils.text import format_lazy
from django_filters.widgets import BooleanWidget
from drf_spectacular.plumbing import build_parameter_type
from drf_spectacular.utils import OpenApiParameter
from rest_framework import filters

from waldur_core.core import access
from waldur_core.core import filters as core_filters
from waldur_core.core import hooks as core_hooks
from waldur_core.core import serializers as core_serializers
from waldur_core.core import utils as core_utils
from waldur_core.core.models import User
from waldur_core.logging import matching, models, utils
from waldur_core.logging.enums import ROLE_DEFINITION_EVENTS
from waldur_core.logging.event_logger import expand_event_groups
from waldur_core.logging.log import can_view_actor_details


class BaseHookFilter(django_filters.FilterSet):
    author_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="user__uuid"
    )
    author_fullname = django_filters.CharFilter(
        method="filter_by_full_name", label="User full name contains"
    )
    query = django_filters.CharFilter(
        method="filter_by_author_query",
        label="Filter by author name, username and email",
    )
    author_username = django_filters.CharFilter(field_name="user__username")
    author_email = django_filters.CharFilter(field_name="user__email")
    is_active = django_filters.BooleanFilter(widget=BooleanWidget)
    last_published = django_filters.DateTimeFilter()

    class Meta:
        model = models.BaseHook
        fields = []

    def filter_by_full_name(self, queryset, name, value):
        return core_filters.filter_by_full_name(queryset, value, "user")

    def filter_by_author_query(self, queryset, name, value):
        return queryset.filter(
            Q(user__first_name__icontains=value)
            | Q(user__last_name__icontains=value)
            | Q(user__username__icontains=value)
            | Q(user__email__icontains=value)
        ).distinct()


class WebHookFilter(BaseHookFilter):
    class Meta:
        model = models.WebHook
        fields = ("destination_url", "content_type")


class EmailHookFilter(BaseHookFilter):
    class Meta:
        model = models.EmailHook
        fields = ("email",)


class EventFilter(django_filters.FilterSet):
    created_from = core_filters.TimestampFilter(field_name="created", lookup_expr="gte")
    created_to = core_filters.TimestampFilter(field_name="created", lookup_expr="lt")
    message = django_filters.CharFilter(lookup_expr="icontains")
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        method="filter_customer_uuid",
        label="Customer UUID",
    )
    project_uuid = core_filters.RelatedUUIDFilter(
        view_name="project-detail", method="filter_project_uuid", label="Project UUID"
    )
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", method="filter_user_uuid", label="User UUID"
    )
    role_uuid = core_filters.RelatedUUIDFilter(
        view_name="role-detail",
        method="filter_role_uuid",
        label="Role UUID. Matches changes to the role's definition, not its grants.",
    )
    auth_method = django_filters.CharFilter(
        method="filter_auth_method", label="Authentication method"
    )
    pat_uuid = django_filters.CharFilter(
        method="filter_pat_uuid", label="Personal access token UUID"
    )
    o = django_filters.OrderingFilter(fields=("created",))

    class Meta:
        model = models.Event
        fields = []

    @staticmethod
    def _named_or_filed_on(queryset, model, key, value):
        """Events whose context names the object, or that are filed on its feed.

        Not every event filed on a feed carries the object's UUID in its
        context (a cost policy's actions, `role_granted`), yet `?scope=` lists
        them, so the UUID filter matches the feed too.

        Both halves pick event ids through an index and are joined with UNION;
        keep it that way. `context ->> key` (KT) is what the `log_event_proj` /
        `log_event_org` expression indexes cover, while the plain
        `context__key` lookup compiles to `->` and scans the table. And an OR
        of the two conditions cannot use either index, so it scans the table
        too.
        """
        named = (
            models.Event.objects.alias(named_uuid=KT(f"context__{key}"))
            .filter(named_uuid=value.hex)
            .order_by()
            .values("pk")
        )
        filed = models.Feed.objects.filter(
            content_type=ContentType.objects.get_for_model(model),
            object_id__in=model.objects.filter(uuid=value).values("pk"),
        ).values("event_id")
        return queryset.filter(pk__in=named.union(filed))

    def filter_customer_uuid(self, queryset, name, value):
        customer_model = core_hooks.get_customer_model()
        if customer_model is None:
            return queryset.none()
        return self._named_or_filed_on(queryset, customer_model, "customer_uuid", value)

    def filter_project_uuid(self, queryset, name, value):
        # Project.objects includes removed projects, whose events stay listed.
        project_model = core_hooks.get_project_model()
        if project_model is None:
            return queryset.none()
        return self._named_or_filed_on(queryset, project_model, "project_uuid", value)

    def filter_user_uuid(self, queryset, name, value):
        return queryset.filter(context__user_uuid=value.hex)

    def filter_role_uuid(self, queryset, name, value):
        # The event types keep this on an index: role_uuid has none.
        return queryset.filter(
            event_type__in=ROLE_DEFINITION_EVENTS, context__role_uuid=value.hex
        )

    # How an event's actor authenticated is visible to staff and support only,
    # so filtering by it must not let anyone else probe for it either.
    def _can_filter_by_actor_details(self):
        return can_view_actor_details(getattr(self.request, "user", None))

    def filter_auth_method(self, queryset, name, value):
        if not self._can_filter_by_actor_details():
            return queryset.none()
        return queryset.filter(context__auth_method=value)

    def filter_pat_uuid(self, queryset, name, value):
        if not self._can_filter_by_actor_details():
            return queryset.none()
        return queryset.filter(context__pat_uuid=value)


class EventFilterBackend(filters.BaseFilterBackend):
    """Staff and global support see every event. Others name what they look
    at: the events of a scope whose events they may read (`scope`), or the
    events filed on them, made by them or affecting them (their own UUID in
    `related_user_uuid`); without either they see none. Events that an
    event-type guard hides from the caller are left out.

    Staff and global support may name any user in `related_user_uuid`.
    """

    # Read by waldur_core.core.access: the first paragraph of the docstring
    # says what lists and retrieves show.
    access_visibility = access.CUSTOM_VISIBILITY

    def filter_queryset(self, request, queryset, view):
        event_types = request.query_params.getlist("event_type")
        if event_types:
            queryset = queryset.filter(event_type__in=event_types)

        features = request.query_params.getlist("feature")
        if features:
            queryset = queryset.filter(event_type__in=expand_event_groups(features))

        has_scope_filter = False

        if "related_user_uuid" in request.query_params:
            has_scope_filter = True
            queryset = self._filter_related_user(
                request, queryset, request.query_params["related_user_uuid"]
            )

        if "scope" in request.query_params:
            has_scope_filter = True
            field = core_serializers.GenericRelatedField(
                related_models=utils.get_loggable_models()
            )
            field._context = {"request": request}
            scope = field.to_internal_value(request.query_params["scope"])

            scoped = utils.filter_events_for_scope(request.user, scope, queryset)
            if scoped is None:
                return queryset.none()
            queryset = scoped

        if (
            not has_scope_filter
            and not request.user.is_staff
            and not request.user.is_support
        ):
            # If user is not staff nor support, he is allowed to see
            # events related to particular scope only.
            queryset = queryset.none()

        return utils.exclude_hidden_events(request.user, queryset)

    def _filter_related_user(self, request, queryset, related_user_uuid):
        """
        List of events linked to the user via Feed, user_uuid, or
        affected_user_uuid, and the events about invitations addressed to
        their email.
        """
        if not core_utils.is_uuid_like(related_user_uuid):
            return queryset.none()

        try:
            related_user = User.objects.get(uuid=related_user_uuid)
        except User.DoesNotExist:
            return queryset.none()

        requester = request.user
        if not (
            requester.is_staff
            or requester.is_support
            or related_user.pk == requester.pk
        ):
            return queryset.none()

        # Each way of being related picks event ids through an index of its
        # own (the user's feed, `log_event_user`, `log_event_affected_user`,
        # the event type), joined with UNION. An OR of them, over a join to
        # the feed made distinct, could use none and scanned the table.
        uuid_hex = related_user.uuid.hex
        filed = models.Feed.objects.filter(
            content_type=ContentType.objects.get_for_model(User),
            object_id=related_user.id,
        ).values("event_id")
        events = models.Event.objects.order_by()
        acting = (
            events.alias(user_uuid=KT("context__user_uuid"))
            .filter(user_uuid=uuid_hex)
            .values("pk")
        )
        affected = (
            events.alias(affected_user_uuid=KT("context__affected_user_uuid"))
            .filter(affected_user_uuid=uuid_hex)
            .values("pk")
        )
        invited = events.filter(
            utils.invitation_events_addressed_to(related_user)
        ).values("pk")
        return queryset.filter(pk__in=filed.union(acting, affected, invited))

    def get_schema_operation_parameters(self, view):
        return [
            build_parameter_type(
                name="event_type",
                schema={"type": "array", "items": {"type": "string"}},
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by event type. Can be specified multiple times.",
            ),
            build_parameter_type(
                name="feature",
                schema={"type": "array", "items": {"type": "string"}},
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by feature (event group). Can be specified multiple times.",
            ),
            build_parameter_type(
                name="scope",
                schema={"type": "string", "format": "uri"},
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filter by scope URL.",
            ),
            build_parameter_type(
                name="related_user_uuid",
                schema={"type": "string", "format": "uuid"},
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "Filter events related to a user: Feed scope, actor "
                    "(context.user_uuid), or affected user "
                    "(context.affected_user_uuid), or an invitation addressed "
                    "to their email. Combined with OR. "
                    "Staff/support may target any user; others only themselves."
                ),
                extensions={"x-waldur-operation-id": "users_retrieve"},
            ),
        ]


class EventSubscriptionFilter(django_filters.FilterSet):
    o = django_filters.OrderingFilter(fields=["created"])
    user_uuid = django_filters.CharFilter(field_name="user__uuid")
    user_username = django_filters.CharFilter(field_name="user__username")

    class Meta:
        model = models.EventSubscription
        fields = []


class EventConsumerFilter(django_filters.FilterSet):
    o = django_filters.OrderingFilter(fields=["created"])
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="user__uuid", label="Owner UUID"
    )
    user_username = django_filters.CharFilter(field_name="user__username")
    is_global = django_filters.BooleanFilter(
        method="filter_is_global",
        widget=BooleanWidget,
        label="Consumer is bound to no scope and therefore receives every event",
    )
    delivery = django_filters.ChoiceFilter(
        choices=models.EventConsumer.Delivery.choices
    )

    class Meta:
        model = models.EventConsumer
        fields = []

    def filter_is_global(self, queryset, name, value):
        # is_global is a property (no bindings = unrestricted), so it is
        # expressed here as the absence of EventConsumerScope rows.
        if value:
            return queryset.filter(scopes__isnull=True)
        return queryset.filter(scopes__isnull=False).distinct()


class EventSubscriptionQueueFilter(django_filters.FilterSet):
    o = django_filters.OrderingFilter(fields=["created"])
    event_subscription_uuid = core_filters.RelatedUUIDFilter(
        view_name="event-subscription-detail", field_name="event_subscription__uuid"
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail", field_name="offering_uuid"
    )
    object_type = django_filters.CharFilter(field_name="object_type")

    class Meta:
        model = models.EventSubscriptionQueue
        fields = []


class EmailLogFilter(django_filters.FilterSet):
    subject = django_filters.CharFilter(lookup_expr="icontains")
    body = django_filters.CharFilter(lookup_expr="icontains")
    emails = django_filters.CharFilter(lookup_expr="icontains")
    sent_at = django_filters.DateFilter(field_name="sent_at", lookup_expr="date")
    o = django_filters.OrderingFilter(fields=["sent_at", "subject"])

    class Meta:
        model = models.EmailLog
        fields = [
            "sent_at",
            "subject",
            "body",
            "emails",
        ]


class NotificationSectionChoices(BaseChoiceIterator):
    """The sections of the notification registry (``core_hooks.get_notifications``),
    read whenever the choices are: the structure app registers it once the
    apps are ready, which may be after this module is imported."""

    def __iter__(self):
        for key in sorted(core_hooks.get_notifications()):
            yield key, key


def _section_list():
    return ", ".join(key for key, _ in NotificationSectionChoices())


class MyNotificationFilter(django_filters.FilterSet):
    notification_key = django_filters.CharFilter(
        help_text="Notification key, as app.event_type."
    )
    section = django_filters.MultipleChoiceFilter(
        choices=NotificationSectionChoices(),
        method="filter_section",
        distinct=False,
        help_text="Notification section, the part of the key before the dot. "
        "Several values match any of them.",
        error_messages={
            "invalid_choice": format_lazy(
                "Select a valid choice. %(value)s is not one of the available "
                "choices: {}.",
                lazy(_section_list, str)(),
            )
        },
    )
    status = django_filters.MultipleChoiceFilter(
        choices=models.NotificationDelivery.Status.choices, distinct=False
    )
    unseen = django_filters.BooleanFilter(
        method="filter_unseen",
        widget=BooleanWidget,
        help_text="Only notifications not yet opened (true), or only opened ones (false).",
    )
    created_from = core_filters.TimestampFilter(field_name="created", lookup_expr="gte")
    created_to = core_filters.TimestampFilter(field_name="created", lookup_expr="lt")

    class Meta:
        model = models.NotificationDelivery
        fields = []

    def filter_unseen(self, queryset, name, value):
        return queryset.filter(seen_at__isnull=value)

    def filter_section(self, queryset, name, value):
        return queryset.filter(matching.notification_section_q(value))


class NotificationDeliveryFilter(MyNotificationFilter):
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="user__uuid"
    )
    email = django_filters.CharFilter(lookup_expr="icontains")


class SystemLogFilter(django_filters.FilterSet):
    source = django_filters.ChoiceFilter(choices=models.SystemLog.SourceChoices.choices)
    instance = django_filters.CharFilter(lookup_expr="exact")
    level = django_filters.ChoiceFilter(
        choices=[
            ("INFO", "INFO"),
            ("WARNING", "WARNING"),
            ("ERROR", "ERROR"),
            ("CRITICAL", "CRITICAL"),
        ]
    )
    level_gte = django_filters.NumberFilter(
        field_name="level_number",
        lookup_expr="gte",
        help_text="Min level: 20=INFO, 30=WARNING, 40=ERROR, 50=CRITICAL",
    )
    created_from = core_filters.TimestampFilter(field_name="created", lookup_expr="gte")
    created_to = core_filters.TimestampFilter(field_name="created", lookup_expr="lt")
    logger_name = django_filters.CharFilter(lookup_expr="istartswith")
    message = django_filters.CharFilter(lookup_expr="icontains")
    o = django_filters.OrderingFilter(fields=["created", "level_number", "instance"])

    class Meta:
        model = models.SystemLog
        fields = ["source", "instance", "level", "logger_name"]


class UserDataAccessLogFilter(django_filters.FilterSet):
    """Filter for global data access logs endpoint (staff/support only)."""

    start_date = django_filters.DateFilter(
        field_name="timestamp", lookup_expr="date__gte"
    )
    end_date = django_filters.DateFilter(
        field_name="timestamp", lookup_expr="date__lte"
    )
    accessor_type = django_filters.ChoiceFilter(
        choices=models.UserDataAccessLog.AccessorType.choices
    )
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="target_user__uuid"
    )
    accessor_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="accessor__uuid"
    )
    query = django_filters.CharFilter(method="filter_by_query")
    o = django_filters.OrderingFilter(
        fields=[
            ("timestamp", "timestamp"),
            ("accessor_type", "accessor_type"),
            ("target_user__username", "user_username"),
            ("accessor__username", "accessor_username"),
        ]
    )

    class Meta:
        model = models.UserDataAccessLog
        fields = []

    def filter_by_query(self, queryset, name, value):
        """Full-text search across user and accessor names."""
        return queryset.filter(
            Q(target_user__username__icontains=value)
            | Q(target_user__first_name__icontains=value)
            | Q(target_user__last_name__icontains=value)
            | Q(target_user__email__icontains=value)
            | Q(accessor__username__icontains=value)
            | Q(accessor__first_name__icontains=value)
            | Q(accessor__last_name__icontains=value)
            | Q(accessor__email__icontains=value)
        ).distinct()
