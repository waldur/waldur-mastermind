import logging
from typing import TYPE_CHECKING, cast

from waldur_core.core.utils import broadcast_mail
from waldur_mastermind.support.enums import ProviderHelpdeskBackendTypes
from waldur_mastermind.support.utils import get_issue_thread_headers

from . import SupportBackend, build_backend_id

if TYPE_CHECKING:
    from waldur_mastermind.support.models import ProviderHelpdesk


logger = logging.getLogger(__name__)


class EmailSupportBackend(SupportBackend):
    """Support backend that communicates with providers via email."""

    backend_name = ProviderHelpdeskBackendTypes.EMAIL

    def __init__(self, settings_dict=None, provider_helpdesk=None):
        self.settings_dict = settings_dict or {}
        self.provider_helpdesk = provider_helpdesk

    @classmethod
    def from_settings(cls, settings_dict, provider_helpdesk=None):
        return cls(settings_dict=settings_dict, provider_helpdesk=provider_helpdesk)

    def create_issue(self, issue):
        issue.backend_id = build_backend_id(issue.uuid, "E")
        issue.key = issue.backend_id
        issue.save()

        if self.provider_helpdesk:
            recipients = self.provider_helpdesk.get_notification_emails()
            if recipients:
                context = {
                    "issue": issue,
                    "provider_helpdesk": self.provider_helpdesk,
                }
                try:
                    broadcast_mail(
                        "support",
                        "provider_email_new_ticket",
                        context,
                        recipients,
                        headers=get_issue_thread_headers(issue.uuid),
                    )
                except Exception:
                    logger.exception(
                        "Failed to send new ticket email for issue %s", issue.key
                    )

    def update_issue(self, issue):
        issue.save()

    def delete_issue(self, issue):
        return

    def _author_is_provider_agent(self, comment) -> bool:
        """Is the comment's author an active support user of this desk?

        A provider agent replying through their own desk is the audience of the
        notification, not a recipient. This is the same membership test the
        comment permission check uses, so it also covers an agent commenting
        through ``IssueViewSet.comment``.
        """
        user_id = comment.author.user_id
        if not user_id:
            return False
        # The caller checks that there is one.
        helpdesk = cast("ProviderHelpdesk", self.provider_helpdesk)
        return helpdesk.support_users.filter(user_id=user_id, is_active=True).exists()

    def create_comment(self, comment):
        comment.backend_id = build_backend_id(comment.uuid, "EC")
        comment.save(update_fields=["backend_id"])

        if self.provider_helpdesk and not self._author_is_provider_agent(comment):
            recipients = self.provider_helpdesk.get_notification_emails()
            if recipients:
                context = {
                    "comment": comment,
                    "issue": comment.issue,
                    "provider_helpdesk": self.provider_helpdesk,
                }
                try:
                    broadcast_mail(
                        "support",
                        "provider_email_comment",
                        context,
                        recipients,
                        headers=get_issue_thread_headers(comment.issue.uuid),
                    )
                except Exception:
                    logger.exception(
                        "Failed to send comment email for issue %s",
                        comment.issue.key,
                    )

    def update_comment(self, comment):
        return

    def delete_comment(self, comment):
        return

    def create_attachment(self, attachment):
        attachment.backend_id = build_backend_id(attachment.uuid, "EA")
        attachment.save(update_fields=["backend_id"])

    def delete_attachment(self, attachment):
        return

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

    def attachment_destroy_is_available(self, attachment=None):
        return True
