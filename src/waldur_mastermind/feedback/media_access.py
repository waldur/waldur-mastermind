"""Media access rules for files owned by the feedback app.

See :mod:`waldur_core.media.access`.
"""

from waldur_core.media import access
from waldur_mastermind.feedback.models import FeedbackReport


def _reports_for_user(queryset, user):
    # As FeedbackReportViewSet: the author, staff and support.
    if user.is_staff or user.is_support:
        return queryset
    return queryset.filter(user=user)


access.register(
    access.upload_prefix(FeedbackReport, "screenshot"),
    access.queryset_rule(FeedbackReport, ["screenshot"], _reports_for_user),
)
