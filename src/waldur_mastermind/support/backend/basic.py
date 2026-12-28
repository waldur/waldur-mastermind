from datetime import timedelta
from functools import cached_property
from typing import cast

from django.core.cache import cache
from django.utils import timezone

from waldur_mastermind.support import models
from waldur_mastermind.support.settings_groups import BuiltInDeskSettings

from . import (
    SupportBackend,
    SupportBackendError,
    SupportBackendType,
    build_backend_id,
)


class BasicBackend(SupportBackend):
    backend_name = SupportBackendType.BASIC

    # Waldur holds the only copy of the ticket, so an author changing their own
    # comment leaves nothing out of step.
    comment_author_update_is_supported = True
    comment_author_destroy_is_supported = True

    #: Status a new ticket opens in. `IssueStatus` cannot supply this: it is a
    #: registry of *terminal* statuses only — its `type` has just RESOLVED and
    #: CANCELED — so the non-terminal status a ticket starts in is never a row
    #: in that table.
    default_status = "Open"

    @classmethod
    def from_settings(cls, settings_dict=None):
        """Create a BasicBackend instance, optionally configured from a settings dict."""
        return cls()

    def create_issue(self, issue):
        issue.backend_id = build_backend_id(issue.uuid)
        issue.key = issue.backend_id

        if not issue.status:
            issue.status = self.default_status

        built_in_desk_settings = BuiltInDeskSettings.load()
        if built_in_desk_settings.sla_enabled:
            self._set_sla_deadlines(issue)

        if built_in_desk_settings.auto_assign and not issue.assignee:
            self._auto_assign(issue)

        issue.save()

    def update_issue(self, issue):
        if issue.tracker.has_changed("status"):
            old_status = issue.tracker.previous("status")
            new_status = issue.status
            if not models.IssueStatusTransition.is_transition_allowed(
                old_status, new_status
            ):
                raise SupportBackendError(
                    f"Status transition from '{old_status}' to '{new_status}' is not allowed."
                )

            # Set the resolution date when the issue closes, and clear it again
            # when it is reopened. Assigning `now()` unconditionally would also
            # rewrite the closure timestamp when a ticket moves between two
            # terminal statuses, skewing the "closed this month" count.
            issue.sync_resolution_date()

        issue.save()

    def delete_issue(self, issue):
        return

    def create_comment(self, comment):
        comment.backend_id = build_backend_id(comment.uuid, "C")
        comment.save(update_fields=["backend_id"])

        # Track first response time
        issue = comment.issue
        built_in_desk_settings = BuiltInDeskSettings.load()
        if (
            issue.reporter_id
            and comment.author.user == issue.caller
            and issue.resolution_deadline is None
            and built_in_desk_settings.sla_enabled
        ):
            # The caller's first reply to a ticket staff opened is the first
            # thing the desk has been asked, so the SLA clocks it was created
            # without start here.
            now = timezone.now()
            issue.first_response_deadline = now + timedelta(
                hours=built_in_desk_settings.sla_response_hours
            )
            issue.resolution_deadline = now + timedelta(
                hours=built_in_desk_settings.sla_resolution_hours
            )
            issue.save(update_fields=["first_response_deadline", "resolution_deadline"])

        if issue.first_response_at is None and comment.author.user != issue.caller:
            # On this desk a reporter means staff opened the ticket for the
            # caller to start a conversation (IssueViewSet.perform_create).
            # Nothing has been asked yet, so staff comments only count as a
            # response once the caller has spoken.
            if (
                issue.reporter_id
                and not issue.comments.filter(author__user=issue.caller).exists()
            ):
                return

            issue.first_response_at = timezone.now()
            issue.save(update_fields=["first_response_at"])

    def update_comment(self, comment):
        return

    def delete_comment(self, comment):
        return

    def create_attachment(self, attachment):
        attachment.backend_id = build_backend_id(attachment.uuid, "A")
        attachment.save(update_fields=["backend_id"])

    def delete_attachment(self, attachment):
        return

    def issue_is_active(self, issue) -> bool:
        """Cheaper than the base predicate, and answers the same question.

        `resolution_date` is a stored column that `update_issue`, `set_resolved`
        and `set_canceled` keep in step with the status, and it is already what
        `Issue.objects.open()`, the SLA badge and the support statistics key
        off. Reading it costs nothing, where the base `resolved` property runs
        three or four queries every time. That matters here because these
        predicates are serialized per issue *and per comment*: on the base
        implementation a fifty-comment thread paid several hundred queries and
        as many log lines to render.
        """
        return issue is not None and issue.resolution_date is None

    # A ticket that has reached Resolved or Canceled is closed for changes.
    # Staff are not exempt: the way to add something to a closed ticket is to
    # reopen it, which staff and support can already do. This mirrors the SMAX
    # backend, and keeps `add_comment_is_available` a property of the ticket
    # rather than of whoever is asking.
    def comment_create_is_available(self, issue=None):
        return self.issue_is_active(issue)

    def comment_update_is_available(self, comment=None):
        # Callers always pass one.
        return self.issue_is_active(cast(models.Comment, comment).issue)

    def comment_destroy_is_available(self, comment=None):
        # Callers always pass one.
        return self.issue_is_active(cast(models.Comment, comment).issue)

    def attachment_create_is_available(self, issue=None):
        return self.issue_is_active(issue)

    def attachment_destroy_is_available(self, attachment=None):
        # Deliberately not gated on the ticket being open. Closing a ticket must
        # not strip the only supported way to remove a file from it: an erasure
        # request arrives long after the ticket is resolved, and the alternative
        # is the Django admin or a shell.
        return True

    def get_users(self):
        return

    def pull_priorities(self):
        return

    def create_issue_links(self, *args, **kwargs):
        return

    def get_issue_details(self):
        return {}

    def update_is_available(self, issue=None):
        return True

    def destroy_is_available(self, issue=None):
        return True

    @cached_property
    def _status_workflow(self) -> dict[str, set[str]] | None:
        """The configured workflow as from-status -> to-statuses, or None.

        Read once per backend instance: serializing a list of issues asks for
        every issue's transitions, and querying the table per issue is an N+1.
        """
        transitions: dict[str, set[str]] = {}
        for from_status, to_status in models.IssueStatusTransition.objects.values_list(
            "from_status", "to_status"
        ):
            transitions.setdefault(from_status, set()).add(to_status)
        return transitions or None

    @cached_property
    def _registered_statuses(self) -> set[str]:
        # The default status is included deliberately: `IssueStatus` only ever
        # holds terminal statuses, so without it a ticket resolved by mistake
        # could never be reopened on a deployment that configured no workflow.
        return {self.default_status} | set(
            models.IssueStatus.objects.values_list("name", flat=True)
        )

    def get_available_statuses(self, issue) -> list[str]:
        """Statuses this issue may move to, per the configured workflow.

        `IssueStatusTransition` is the workflow definition. When an operator has
        not defined one, `is_transition_allowed` permits everything, so offer
        the registered statuses instead — that is at least Resolved and Canceled
        on a deployment that configured the terminal statuses at all.
        """
        if self._status_workflow is not None:
            candidates = self._status_workflow.get(issue.status, set())
        else:
            candidates = self._registered_statuses
        return sorted(candidates - {issue.status})

    def _set_sla_deadlines(self, issue):
        # A ticket staff opened for someone else waits on the caller, not on
        # the desk, and may never be answered: an informational message needs
        # no reply. Deadlines set now could only ever mark the desk as
        # breaching, so create_comment sets both when the caller first replies.
        if issue.reporter_id:
            return
        built_in_desk_settings = BuiltInDeskSettings.load()
        response_hours = built_in_desk_settings.sla_response_hours
        resolution_hours = built_in_desk_settings.sla_resolution_hours
        now = timezone.now()
        issue.first_response_deadline = now + timedelta(hours=response_hours)
        issue.resolution_deadline = now + timedelta(hours=resolution_hours)

    def _auto_assign(self, issue):
        strategy = BuiltInDeskSettings.load().auto_assign_strategy
        if strategy == "round_robin":
            assignee = self._get_next_round_robin_assignee()
        else:
            assignee = self._get_least_loaded_assignee()

        if assignee:
            issue.assignee = assignee

    def _get_least_loaded_assignee(self):
        from django.db.models import Count, Q

        support_users = models.SupportUser.objects.filter(
            is_active=True,
            backend_name=self.backend_name,
        )
        if not support_users.exists():
            return None

        return (
            support_users.annotate(
                open_count=Count(
                    "issues",
                    filter=Q(issues__resolution_date__isnull=True),
                )
            )
            .order_by("open_count")
            .first()
        )

    def _get_next_round_robin_assignee(self):
        support_users = list(
            models.SupportUser.objects.filter(
                is_active=True,
                backend_name=self.backend_name,
            )
            .order_by("id")
            .values_list("id", flat=True)
        )
        if not support_users:
            return None

        cache_key = "basic_backend_round_robin_index"
        current_index = cache.get(cache_key, 0)
        next_index = (current_index + 1) % len(support_users)
        cache.set(cache_key, next_index, timeout=None)

        return models.SupportUser.objects.get(id=support_users[current_index])
