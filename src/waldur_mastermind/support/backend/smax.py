import logging
import mimetypes
import os
from typing import cast

from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.template import Context, Template

from waldur_core.configuration import config
from waldur_core.core.enums import CoreStates
from waldur_core.core.models import User as WaldurUser
from waldur_core.core.utils import text2html
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.support import models
from waldur_mastermind.support.backend.smax_utils import (
    Comment,
    Issue,
    SmaxBackend,
    SmaxBackendError,
    User,
)

from . import (
    SupportBackend,
    SupportBackendError,
    SupportBackendType,
    SupportedFormat,
    attachment_backend_name_for,
    operator_desk_issues,
    provider_settings_override,
    synced_attachments,
)

logger = logging.getLogger(__name__)


class SmaxServiceBackend(SupportBackend):
    def __init__(self, settings_override=None):
        self._settings_override = settings_override or {}
        self.manager = SmaxBackend(settings_override=self._settings_override)

    backend_name = SupportBackendType.SMAX

    def _get_config(self, key, default=None):
        """Get config value from provider settings override or Constance."""
        if key in self._settings_override:
            return self._settings_override[key]
        return getattr(config, key, default)

    #: Where the backend connects and with which credentials. A provider
    #: helpdesk takes all of these from the operator or none of them. The
    #: tenant is not among them: a tenant of its own on the operator's SMAX,
    #: with the operator's account, sends no credentials anywhere else.
    connection_settings = ("SMAX_API_URL", "SMAX_LOGIN", "SMAX_PASSWORD")
    #: Entity ids are per tenant, so another tenant is another desk.
    desk_settings = ("SMAX_API_URL", "SMAX_TENANT_ID")

    @classmethod
    def from_settings(cls, settings_dict):
        """Create a SmaxServiceBackend with provider-specific settings."""
        return cls(
            settings_override=provider_settings_override(
                settings_dict, cls.connection_settings
            )
        )

    summary_max_length = 140
    message_format = SupportedFormat.HTML

    def get_or_create_support_user_by_waldur_user(
        self, waldur_user: WaldurUser
    ) -> models.SupportUser:
        support_user, _ = models.SupportUser.objects.get_or_create(
            user=waldur_user,
            backend_name=self.backend_name,
            is_active=True,
            defaults={"name": waldur_user.full_name or waldur_user.username},
        )

        if support_user.backend_id:
            return support_user

        backend_user = self.manager.get_user_by_email(waldur_user.email)

        if not backend_user:
            user = User(
                support_user.user.email,
                support_user.user.full_name,
            )
            backend_user = self.manager.add_user(user)

        support_user.backend_id = backend_user.id
        support_user.save()
        return support_user

    def create_issue(self, issue: models.Issue):
        """Create SMAX issue"""
        issue.begin_creating()
        issue.save()

        if issue.reporter:
            support_user = issue.reporter
        elif issue.caller:
            support_user = self.get_or_create_support_user_by_waldur_user(issue.caller)
            issue.reporter = support_user
            issue.save()
        else:
            raise SmaxBackendError(
                "Issue is not created because no caller is specified."
            )

        # A reporter is always connected to a Waldur user.
        waldur_user = cast(WaldurUser, support_user.user)
        user = User(
            waldur_user.email,
            waldur_user.full_name,
        )

        # check issue type to category mapping
        category_id = ""
        if models.RequestType.objects.filter(
            issue_type_name=issue.type, backend_name=self.backend_name
        ).exists():
            category_id = models.RequestType.objects.get(
                issue_type_name=issue.type, backend_name=self.backend_name
            ).backend_id

        if issue.resource:
            if isinstance(issue.resource, orders_models.Order):
                resource_name = issue.resource.resource.name
            else:
                resource_name = issue.resource.name
        else:
            resource_name = None

        new_smax_issue = Issue(
            summary=issue.summary,
            description=issue.description,
            organisation_name=issue.customer.name if issue.customer else None,
            project_name=issue.project.name if issue.project else None,
            resource_name=resource_name,
            category_id=category_id,
        )

        smax_issue = self.manager.add_issue(user, new_smax_issue)
        issue.backend_id = smax_issue.id
        issue.key = smax_issue.id
        issue.status = smax_issue.status
        issue.backend_name = self.backend_name
        issue.set_ok()
        issue.save()
        return smax_issue

    def update_waldur_issue_from_smax(self, issue):
        # Skip issues that have not been pushed to SMAX yet — SMAX returns
        # HTTP 500 "Invalid entity id 'None'" when we query with a missing id.
        if not issue.backend_id:
            logger.debug(
                "Skipping SMAX sync for issue %s: no backend_id assigned yet.",
                issue.id,
            )
            return

        # update an issue
        backend_user = None
        try:
            backend_issue = self.manager.get_issue(issue.backend_id)
            if backend_issue is None:
                logger.warning(
                    "SMAX returned no data for issue %s (backend_id=%s); skipping sync.",
                    issue.id,
                    issue.backend_id,
                )
                return
            issue.description = backend_issue.description
            issue.summary = backend_issue.summary
            issue.status = backend_issue.status
            issue.save()

            # update comments
            issue_comments = backend_issue.comments

            for backend_comment in issue_comments:
                waldur_comment = models.Comment.objects.filter(
                    backend_name=self.backend_name, backend_id=backend_comment.id
                ).first()
                if waldur_comment is not None:
                    self._update_comment_from_smax(waldur_comment, backend_comment)
                    continue

                backend_user = self.manager.get_user(backend_comment.backend_user_id)
                if backend_user is None:
                    logger.warning(
                        "SMAX returned no user for comment %s (issue=%s, backend_user_id=%s); skipping.",
                        backend_comment.id,
                        issue.id,
                        backend_comment.backend_user_id,
                    )
                    continue

                # Check for duplicates before get_or_create
                existing_users = models.SupportUser.objects.filter(
                    backend_id=backend_user.id,
                    backend_name=self.backend_name,
                )

                if existing_users.count() > 1:
                    logger.error(
                        f"Multiple SupportUser objects found for backend_id={backend_user.id}. "
                        f"Count: {existing_users.count()}, User IDs: {list(existing_users.values_list('id', flat=True))}"
                    )
                    # Use the first one for now
                    support_user = existing_users.first()
                    created = False
                else:
                    support_user, created = models.SupportUser.objects.get_or_create(
                        backend_id=backend_user.id,
                        backend_name=self.backend_name,
                        defaults=dict(
                            name=backend_user.name,
                        ),
                    )

                if created:
                    logger.info(
                        f"Smax support user {backend_user.name} has been created."
                    )

                try:
                    # A savepoint, so that a failed insert leaves the
                    # surrounding transaction usable.
                    with transaction.atomic():
                        models.Comment.objects.create(
                            backend_name=self.backend_name,
                            issue_id=issue.id,
                            author=support_user,
                            description=backend_comment.description,
                            is_public=backend_comment.is_public,
                            backend_id=backend_comment.id,
                            state=CoreStates.OK,
                        )
                except IntegrityError:
                    # Another writer recorded the comment after the check
                    # above: a concurrent sync of the ticket, or the push of
                    # a comment written in Waldur, which SMAX announces by
                    # webhook before the push has saved its id.
                    recorded = models.Comment.objects.filter(
                        backend_name=self.backend_name,
                        backend_id=backend_comment.id,
                    )
                    waldur_comment = recorded.filter(issue=issue).first()
                    if waldur_comment is None:
                        if not recorded.exists():
                            # Not a duplicate of this comment after all.
                            raise
                        logger.error(
                            "Smax comment %s of issue %s is recorded on another "
                            "issue; skipping.",
                            backend_comment.id,
                            issue.id,
                        )
                        continue
                    logger.info(
                        "Smax comment %s is already recorded; updating it.",
                        backend_comment.id,
                    )
                    self._update_comment_from_smax(waldur_comment, backend_comment)
                    continue
                logger.info(f"Smax comment {backend_comment.id} has been created.")

            issue_comments_ids = [c.id for c in issue_comments]
            count = (
                models.Comment.objects.filter(
                    backend_name=self.backend_name,
                    issue=issue,
                )
                .exclude(backend_id__in=issue_comments_ids)
                .delete()[0]
            )

            if count:
                logger.info(
                    f"Smax comments have been deleted. Count: {count}, issue ID: {issue.id}"
                )

            # update attachments
            issue_attachments = backend_issue.attachments

            backend_name = attachment_backend_name_for(issue) or self.backend_name
            for backend_attachment in issue_attachments:
                # Ids are unique within the desk, and so on the ticket, whatever
                # name a copy is filed under (see synced_attachments).
                if issue.attachments.filter(backend_id=backend_attachment.id).exists():
                    continue
                if models.Attachment.objects.filter(
                    backend_name=backend_name, backend_id=backend_attachment.id
                ).exists():
                    logger.warning(
                        "SMAX attachment %s of issue %s is already recorded on "
                        "another issue; skipping.",
                        backend_attachment.id,
                        issue.id,
                    )
                    continue

                backend_user = self.manager.get_user(backend_attachment.backend_user_id)
                if backend_user is None:
                    logger.warning(
                        "SMAX returned no user for attachment %s (issue=%s, backend_user_id=%s); skipping.",
                        backend_attachment.id,
                        issue.id,
                        backend_attachment.backend_user_id,
                    )
                    continue

                # Check for duplicates before get_or_create
                existing_users = models.SupportUser.objects.filter(
                    backend_id=backend_user.id,
                    backend_name=self.backend_name,
                )

                if existing_users.count() > 1:
                    logger.error(
                        f"Multiple SupportUser objects found for backend_id={backend_user.id}. "
                        f"Count: {existing_users.count()}, User IDs: {list(existing_users.values_list('id', flat=True))}"
                    )
                    # Use the first one for now
                    support_user = existing_users.first()
                    created = False
                else:
                    support_user, created = models.SupportUser.objects.get_or_create(
                        backend_id=backend_user.id,
                        backend_name=self.backend_name,
                        defaults=dict(
                            name=backend_user.name,
                        ),
                    )

                if created:
                    logger.info(
                        f"Smax support user {backend_user.name} has been created."
                    )

                if not issue.reporter:
                    logger.info("Issue reporter does not exist.")
                    continue

                waldur_attachment = models.Attachment.objects.create(
                    issue=issue,
                    backend_id=backend_attachment.id,
                    backend_name=backend_name,
                    state=CoreStates.OK,
                    author=support_user,
                )

                waldur_attachment.file.save(
                    backend_attachment.filename,
                    ContentFile(self.manager.attachment_download(backend_attachment)),
                )

            issue_attachments_ids = [a.id for a in issue_attachments]
            count = (
                synced_attachments(issue, self.backend_name)
                .exclude(backend_id__in=issue_attachments_ids)
                .delete()[0]
            )

            if count:
                logger.info(
                    f"Smax attachments have been deleted. Count: {count}, issue ID: {issue.id}"
                )
        except models.SupportUser.MultipleObjectsReturned as e:
            logger.error(
                f"Multiple SupportUser objects returned when updating issue {issue.id}: {str(e)}"
            )
            # Additional diagnostics
            if backend_user is not None:
                duplicates = models.SupportUser.objects.filter(
                    backend_id=backend_user.id,
                    backend_name=self.backend_name,
                )
                logger.error(
                    f"Duplicate SupportUser objects for backend_id={backend_user.id}: "
                    f"IDs={list(duplicates.values_list('id', flat=True))}"
                )
        except Exception as e:
            logger.error(f"Error updating issue {issue.id} from SMAX: {str(e)}")
            raise

    def _update_comment_from_smax(self, waldur_comment, backend_comment):
        waldur_comment.description = backend_comment.description
        waldur_comment.is_public = backend_comment.is_public
        try:
            # With update_fields, a row deleted meanwhile (the copy a pushed
            # comment replaces) fails the save instead of being inserted again.
            with transaction.atomic():
                waldur_comment.save(update_fields=["description", "is_public"])
        except models.Comment.NotUpdated:
            logger.info(
                "Smax comment %s is no longer recorded; skipping its update.",
                waldur_comment.backend_id,
            )

    def sync_single_issue(self, issue):
        """
        Synchronize a single issue's data from SMAX.

        This method is used by both webhooks and manual sync to ensure
        consistent behavior across all sync triggers.

        Args:
            issue: The Issue model instance to sync.
        """
        self.update_waldur_issue_from_smax(issue)

    def sync_issues(self, issue_id=None):
        issues = operator_desk_issues(self.backend_name)

        if issue_id:
            issues = issues.filter(id=issue_id)

        for issue in issues:
            try:
                self.sync_single_issue(issue)
            except Exception as e:
                logger.exception(f"Failed to sync issue {issue.key}: {e}")
                # Re-raise for single issue sync so caller knows it failed
                if issue_id:
                    raise

    def pull_support_users(self):
        # placeholder, traversing all SMAX users might be overly costly
        pass

    def create_smax_user_for_support_user(
        self, support_user: models.SupportUser
    ) -> User:
        # Only a support user pulled from a desk may have no Waldur user, and that
        # one has a backend id already.
        waldur_user = cast(WaldurUser, support_user.user)
        smax_user = User(
            email=waldur_user.email,
            name=waldur_user.full_name,
        )
        self.manager.add_user(smax_user)
        support_user.backend_id = smax_user.id
        support_user.backend_name = self.backend_name
        support_user.save()
        return smax_user

    def get_smax_user_id_for_support_user(self, support_user):
        if (
            not support_user.backend_name
            or support_user.backend_name != self.backend_name
        ) and not support_user.backend_id:
            return self.create_smax_user_for_support_user(support_user).id

        return support_user.backend_id

    def create_comment(self, comment: models.Comment):
        """Create Smax comment"""
        comment.begin_creating()
        comment.save()

        backend_user_id = self.get_smax_user_id_for_support_user(comment.author)
        smax_comment = Comment(
            description=comment.description,
            backend_user_id=backend_user_id,
            is_public=comment.is_public,
        )

        smax_comment = self.manager.add_comment(comment.issue.backend_id, smax_comment)
        comment.backend_id = smax_comment.id
        comment.backend_name = self.backend_name
        comment.set_ok()
        try:
            with transaction.atomic():
                comment.save()
        except IntegrityError:
            # SMAX announces the new comment by webhook, and the sync it
            # prompts can record the comment before its id is saved here.
            # Keep this comment, which has the real author, and drop the copy.
            copies = (
                models.Comment.objects.filter(
                    backend_name=self.backend_name, backend_id=smax_comment.id
                )
                .exclude(pk=comment.pk)
                .filter(issue=comment.issue)
            )
            if not copies.exists():
                logger.error(
                    "Smax comment %s of issue %s is recorded elsewhere; "
                    "not replacing it.",
                    smax_comment.id,
                    comment.issue_id,
                )
                raise
            with transaction.atomic():
                copies.delete()
                comment.save()
        return smax_comment

    def update_comment(self, comment: models.Comment):
        comment.schedule_updating()
        comment.begin_updating()
        comment.save()

        smax_comment = Comment(
            description=comment.description,
            # Set when the comment was pushed or pulled.
            backend_user_id=cast(str, comment.author.backend_id),
            is_public=comment.is_public,
            id=comment.backend_id,
        )

        self.manager.update_comment(comment.issue.backend_id, smax_comment)

        comment.set_ok()
        comment.save()
        return smax_comment

    def delete_comment(self, comment: models.Comment):
        comment.schedule_deleting()
        comment.begin_deleting()
        comment.save()

        self.manager.delete_comment(comment.issue.backend_id, comment.backend_id)

        comment.set_ok()
        comment.save()
        return

    def create_attachment(self, attachment: models.Attachment):
        if (
            not attachment.issue.backend_id
            or attachment.issue.backend_name != self.backend_name
        ):
            return

        # A file with no author, such as the purchase order of a marketplace
        # order, is uploaded as the user the ticket was filed as.
        uploader = attachment.author or attachment.issue.reporter
        if not uploader:
            raise SupportBackendError(
                "SMAX needs a user to upload the file as, and the file has no "
                "author and its ticket no reporter."
            )

        backend_user_id = self.get_smax_user_id_for_support_user(uploader)

        file_name = os.path.basename(cast(str, attachment.file.name))
        mime_type = attachment.mime_type

        if not mime_type:
            mime_type, _ = mimetypes.guess_type(file_name)

        file_content = attachment.file.read()

        if not file_content:
            return

        backend_attachment = self.manager.create_attachment(
            attachment.issue.backend_id,
            backend_user_id,
            file_name,
            mime_type,
            file_content,
        )
        attachment.backend_id = backend_attachment.id
        attachment.backend_name = self.get_attachment_backend_name()
        attachment.save()
        return

    def delete_attachment(self, attachment: models.Attachment):
        if (
            not attachment.issue.backend_id
            or attachment.issue.backend_name != self.backend_name
            or not attachment.backend_id
            or not self.holds_attachment(attachment)
        ):
            return

        self.manager.delete_attachment(
            attachment.issue.backend_id, attachment.backend_id
        )
        attachment.backend_id = ""
        attachment.backend_name = ""
        attachment.save()
        return

    def create_issue_links(self, issue, linked_issues):
        if not issue.backend_id or issue.backend_name != self.backend_name:
            return

        for linked_issue in linked_issues:
            if (
                not linked_issue.backend_id
                or linked_issue.backend_name != self.backend_name
            ):
                continue

            self.manager.create_issue_link(issue.backend_id, linked_issue.backend_id)
            logger.info(
                f"Created issue link between {issue.backend_id} and {linked_issue.backend_id}."
            )

    def create_confirmation_comment(self, issue, comment_tmpl=""):
        if not comment_tmpl:
            comment_tmpl = self.get_confirmation_comment_template(issue.type)

        if not comment_tmpl:
            return

        body = (
            Template(comment_tmpl)
            .render(Context({"issue": issue}, autoescape=False))
            .strip()
        )

        # SMAX doesn't support new lines
        body = text2html(body)

        integration_user_upn = self.manager.get_user_by_upn(
            self._get_config("SMAX_LOGIN")
        )
        comment = Comment(
            description=body,
            backend_user_id=integration_user_upn.id,
            is_public=True,
            is_system=True,
        )
        return self.manager.add_comment(issue.backend_id, comment)

    def comment_create_is_available(self, issue=None):
        return self.issue_is_active(issue)

    def comment_update_is_available(self, comment=None):
        # Callers always pass one.
        return self.issue_is_active(cast(models.Comment, comment).issue)

    def comment_destroy_is_available(self, comment=None):
        # Callers always pass one.
        return self.issue_is_active(cast(models.Comment, comment).issue)

    def attachment_destroy_is_available(self, attachment=None):
        # Callers always pass one.
        return self.issue_is_active(cast(models.Attachment, attachment).issue)

    def attachment_create_is_available(self, issue=None):
        return self.issue_is_active(issue)
