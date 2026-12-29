import decimal
import json
import logging
from datetime import date, timedelta
from typing import cast

import openportal
from django.core.exceptions import ValidationError
from django.utils import timezone

from waldur_core.core.enums import ReviewStates
from waldur_core.structure import models as structure_models
from waldur_mastermind.invoices import models as invoice_models
from waldur_openportal.settings_groups import MembershipSyncSettings

from . import config, exceptions, models, usage_units, utils
from .enums import MembershipSyncModes

logger = logging.getLogger(__name__)

PROJECT_GRACE_PERIOD_DAYS = 30

# An allocation increase smaller than this many credits, measured against the
# credits last approved, is applied without review. It absorbs rounding
# between the awarding portal and here, so a live award is never held
# pending over a fraction of a credit.
ALLOCATION_REVIEW_THRESHOLD = decimal.Decimal(1)

# Credits are stored with this many decimal places
# (ManagedProject.approved_credits / pending_allocation), and compared at
# that fixed precision. The precision the awarding portal sent the
# allocation with is in its own units, not in credits: a template mapping
# 100 GPU hours to one credit turns a whole-GPU-hour change into a
# hundredth of a credit, which rounding at the sent precision would drop.
# Noise below a credit is absorbed by ALLOCATION_REVIEW_THRESHOLD instead.
MAX_CREDIT_PLACES = 7
CREDIT_QUANTUM = decimal.Decimal(1).scaleb(-MAX_CREDIT_PLACES)


def round_credits(credits) -> decimal.Decimal:
    """Credits at the precision they are stored and compared with."""
    if not isinstance(credits, decimal.Decimal):
        # str() first, so a float is taken at the value it prints as, not
        # at its binary expansion.
        credits = decimal.Decimal(str(credits))
    return credits.quantize(CREDIT_QUANTUM, rounding=decimal.ROUND_HALF_UP)


def _format_credits(credits) -> str:
    """Credits for a reviewer to read: 1500, not 1500.0000000."""
    if credits is None:
        return "none"
    return f"{decimal.Decimal(credits).normalize():f}"


def is_live_award(managed_project: "models.ManagedProject") -> bool:
    """
    Whether the award runs a live project: attached to a project that is not
    removed, and approved, or pending only for an allocation increase. Every
    change to a live award except an allocation increase is applied without
    review. A pending award with a project but no pending allocation (e.g.
    waiting to be attached to an existing project) is not live.
    """
    project = managed_project.project
    if project is None or project.is_removed:
        return False
    if managed_project.is_approved():
        return True
    return (
        managed_project.is_pending() and managed_project.pending_allocation is not None
    )


def declines_increase_only(managed_project: "models.ManagedProject") -> bool:
    """
    Whether rejecting this award declines only the allocation increase it
    waits for, keeping the award running: it is live and credits were
    already approved for it. An award whose first allocation is held (one
    approved at creation with no credits, say) has nothing to keep running,
    so rejecting it rejects the award.
    """
    return (
        is_live_award(managed_project)
        and managed_project.pending_allocation is not None
        and managed_project.approved_credits is not None
        and managed_project.approved_credits > 0
    )


def credits_under_review(
    managed_project: "models.ManagedProject",
) -> decimal.Decimal | None:
    """
    The allocation, in credits, a reviewer approves when approving this award
    now: the pending increase if one waits, otherwise the requested
    allocation. None if the award asks for no allocation.
    """
    if managed_project.pending_allocation is not None:
        return round_credits(managed_project.pending_allocation)
    project_template = managed_project.get_project_template()
    allocation = managed_project.get_details().allocation
    if project_template is None or allocation is None:
        return None
    return round_credits(
        decimal.Decimal(str(project_template.convert_to_credits(allocation)))
    )


def _trim_job(job, max_len: int = 256) -> str:
    s = str(job)
    if len(s) <= max_len:
        return s
    half = (max_len - 3) // 2
    return f"{s[:half]}...{s[-(max_len - 3 - half) :]}"


class OpenPortalBoard:
    """
    This class implements the OpenPortal job board interface,
    letting you get jobs, process them, and send back results.

    See also: https://github.com/isambard-sc/openportal
    """

    def __init__(self, destination: openportal.Destination | str | None = None):
        # make sure that the OpenPortal config is loaded
        if not config.ensure_config_loaded():
            raise exceptions.OpenPortalError(
                "OpenPortal is not enabled or configuration is not available"
            )

        if destination is not None:
            if not isinstance(destination, openportal.Destination):
                destination = openportal.Destination(destination)

        self._destination = destination

    def _to_project_identifier(self, project) -> openportal.ProjectIdentifier:
        """
        Convert the passed (any) object into a ProjectIdentifier
        """
        if not isinstance(project, openportal.ProjectIdentifier):
            try:
                project = openportal.ProjectIdentifier(project)
            except Exception:
                project = openportal.ProjectIdentifier(f"{project}.{self.portal()}")

        return project

    def _to_local_project_identifier(self, project) -> openportal.ProjectIdentifier:
        """
        Convert the passed (any) object into a ProjectIdentifier belonging to
        THIS portal.

        Not the same as _to_project_identifier, which qualifies a bare name
        with self.portal() - the portal at the head of this board's
        destination, i.e. the REMOTE portal that raised the award. That is
        right for an identifier that belongs to the remote portal and wrong
        for one that belongs to us: an award raised by portal "awarding"
        has the destination "awarding.receiving.cluster", so a local project
        named through _to_project_identifier came out as "proj.awarding" rather
        than "proj.receiving", and nothing that looks a local identifier up would
        ever find it (see filters._identifiers_for_project_uuid, which builds
        the same string from get_portal(), and tasks.refresh_remote_award,
        which discards identifiers whose portal is not this one).

        openportal.get_portal() is the local portal, and is what every other
        caller in this app already uses for this.

        Raises exceptions.OpenPortalError if handed an identifier that is
        already qualified with some other portal.
        """
        local_portal = openportal.get_portal()

        if not isinstance(project, openportal.ProjectIdentifier):
            try:
                project = openportal.ProjectIdentifier(project)
            except Exception:
                return openportal.ProjectIdentifier(f"{project}.{local_portal}")

        # An identifier that arrived already qualified must be qualified with
        # OUR portal - it is about to be stored or looked up as a local one.
        # Anything else is a bug in the caller, and a silent one: it would be
        # written to ManagedProject.local_identifier and simply never match.
        if str(project.portal) != str(local_portal):
            raise exceptions.OpenPortalError(
                f"Project identifier {project} is for portal {project.portal}, "
                f"not the local portal {local_portal} - refusing to use it as a "
                "local identifier."
            )

        return project

    def portal(self) -> openportal.PortalIdentifier:
        """
        Return the name of the portal that represents the web portal
        connected to by the Bridge managed by this board.
        """
        try:
            # A missing destination is reported below, like any other failure.
            return openportal.PortalIdentifier(
                # self._destination may be None; AttributeError is caught and re-raised below.
                self._destination.agents[0]  # ty: ignore[missing-union-attribute]
            )
        except Exception as e:
            logger.error(
                f"Failed to get portal name from destination {self._destination}: {e}"
            )
            raise exceptions.OpenPortalError(
                f"Failed to get portal name from destination {self._destination}: {e}"
            )

    def destination(self) -> openportal.Destination:
        """
        Return the destination that this board is connected to.
        This is the destination that the OpenPortal Bridge is connected to.
        """
        if self._destination is None:
            raise exceptions.OpenPortalError("Board is not connected to a destination")

        return self._destination

    def offering(self) -> str:
        """
        Return the offering connected to this board. This is the final agent
        name in the destination
        """
        if self._destination is None:
            raise exceptions.OpenPortalError("Board is not connected to a destination")

        return str(self._destination.agents[-1])

    def health(self):
        if not config.is_config_available():
            raise exceptions.OpenPortalError(
                "OpenPortal is not enabled or configuration is not available"
            )

        try:
            health = openportal.health()
        except Exception as e:
            raise exceptions.OpenPortalError(f"Failed to get OpenPortal health: {e}")

        if not health.is_healthy():
            logger.error(f"OpenPortal is not healthy: {health}")
            raise exceptions.OpenPortalError(f"OpenPortal is not healthy: {health}")

    def fetch_job(self, job_id: str) -> openportal.Job:
        """
        Fetch the OpenPortal job with the specified job_id
        """
        if not config.is_config_available():
            raise exceptions.OpenPortalError(
                f"OpenPortal is not available - cannot fetch job with ID '{job_id}'"
            )

        try:
            job = openportal.fetch_job(str(job_id))
        except Exception as e:
            raise exceptions.OpenPortalError(
                f"Failed to fetch job with ID '{job_id}': {e}"
            )

        return job

    def fetch_notification(self, notification_id: str) -> openportal.Notification:
        """
        Fetch the OpenPortal notification with the specified notification_id
        """
        if not config.is_config_available():
            raise exceptions.OpenPortalError(
                "OpenPortal is not available - cannot fetch notification"
                f" with ID '{notification_id}'"
            )

        try:
            notification = openportal.fetch_notification(str(notification_id))
        except Exception as e:
            raise exceptions.OpenPortalError(
                f"Failed to fetch notification with ID '{notification_id}': {e}"
            )

        return notification

    def _get_project_template(
        self, managed_project: models.ManagedProject, details: openportal.AwardDetails
    ) -> models.ProjectTemplate:
        """
        Get the project class for the managed project.

        Note that this will delete the ManagedProject if the project class
        is invalid and cannot be determined. This is because an invalid
        project class means that this project cannot be created
        """
        if managed_project.has_project_template():
            managed_project.set_details(managed_project.merge_details(details))
            managed_project.save()
            return managed_project.get_project_template()

        if not managed_project.has_remote_identifier():
            models.ManagedProjectAuditEntry.record(
                managed_project,
                models.ManagedProjectAuditEventType.DELETED,
                note="Deleted: ManagedProject does not have a remote identifier set",
            )
            managed_project.delete()

            raise exceptions.ManagedProjectRejectedError(
                f"ManagedProject {managed_project} does not have an identifier set"
            )

        identifier = managed_project.get_remote_identifier()

        # get the project class of the new project
        if details.project_template is None:
            models.ManagedProjectAuditEntry.record(
                managed_project,
                models.ManagedProjectAuditEventType.DELETED,
                note="Deleted: project template is not set in project details",
            )
            managed_project.delete()

            raise exceptions.ManagedProjectRejectedError(
                f"Project template is not set for project {details}"
            )

        if not isinstance(details.project_template, openportal.ProjectTemplate):
            models.ManagedProjectAuditEntry.record(
                managed_project,
                models.ManagedProjectAuditEventType.DELETED,
                note=f"Deleted: invalid project class '{details.project_template}'",
            )
            managed_project.delete()

            raise exceptions.ManagedProjectRejectedError(
                f"Invalid project class: {details.project_template}"
            )

        project_template = str(details.project_template).strip()

        if len(project_template) == 0:
            models.ManagedProjectAuditEntry.record(
                managed_project,
                models.ManagedProjectAuditEventType.DELETED,
                note="Deleted: project class is empty",
            )
            managed_project.delete()

            raise exceptions.ManagedProjectRejectedError(
                f"Project class is empty for project {managed_project}"
            )

        # Make sure that we are the right board to manage this project
        project_destination = managed_project.get_destination()

        if project_destination != self.destination():
            logger.error(
                f"ManagedProject {managed_project} is not managed by this board. "
                f"Expected destination {self.destination()}, got {project_destination}."
            )
            models.ManagedProjectAuditEntry.record(
                managed_project,
                models.ManagedProjectAuditEventType.DELETED,
                note=(
                    f"Deleted: destination mismatch — expected {self.destination()}, "
                    f"got {project_destination}"
                ),
            )
            managed_project.delete()

            raise exceptions.ManagedProjectRejectedError(
                f"ManagedProject {managed_project} is not managed by this board. "
                f"Expected destination {self.destination()}, got {project_destination}."
            )

        # See if we have an existing ProjectTemplate for the requesting remote portal and class
        remote_portal = str(identifier.portal)

        try:
            project_template = models.ProjectTemplate.objects.filter(
                portal=remote_portal, name=project_template, offering=self.offering()
            ).first()
        except Exception:
            models.ManagedProjectAuditEntry.record(
                managed_project,
                models.ManagedProjectAuditEventType.DELETED,
                note=(
                    f"Deleted: failed to look up project template "
                    f"{project_template}@{self.offering()} for portal '{remote_portal}'"
                ),
            )
            managed_project.delete()

            logger.warning(
                f"Failed to get the project template for portal {remote_portal} for {project_template}@{self.offering()}. "
                "This suggests that the portal is not allowed to create projects in this template for this offering."
            )
            raise exceptions.ManagedProjectRejectedError(
                f"{project_template}@{self.offering()} is not allowed for portal '{remote_portal}'"
            )

        if not project_template:
            models.ManagedProjectAuditEntry.record(
                managed_project,
                models.ManagedProjectAuditEventType.DELETED,
                note=(
                    f"Deleted: project template {details.project_template}@{self.offering()} "
                    f"not found for portal '{remote_portal}'"
                ),
            )
            managed_project.delete()

            logger.warning(
                f"Failed to get the project template for portal {remote_portal} for {details.project_template}@{self.offering()}. "
                "This suggests that the portal is not allowed to create projects in this template for this offering."
            )
            raise exceptions.ManagedProjectRejectedError(
                f"{details.project_template}@{self.offering()} is not allowed for portal '{remote_portal}'"
            )

        # now check the key, if one is set in ProjectTemplate
        try:
            project_template.assert_matching_key(details.key)
        except Exception:
            models.ManagedProjectAuditEntry.record(
                managed_project,
                models.ManagedProjectAuditEventType.DELETED,
                note=(
                    f"Deleted: key validation failed for project template "
                    f"{details.project_template}@{self.offering()} for portal '{remote_portal}'"
                ),
            )
            managed_project.delete()

            logger.warning(
                f"Failed to validate key for portal {remote_portal} for {details.project_template}@{self.offering()}. "
                "This suggests that the portal was not allowed to create projects in this template for this offering."
            )
            raise exceptions.ManagedProjectRejectedError(
                f"{details.project_template}@{self.offering()} is not allowed for portal '{remote_portal}'"
            )

        # The remote portal is allowed to create projects in this class,
        # so we can now safely save the ManagedProject and create the project
        managed_project.set_project_template(project_template)
        managed_project.set_details(details)
        managed_project.save()

        return project_template

    def _attach_existing_project(
        self,
        managed_project: models.ManagedProject,
        existing_project: structure_models.Project,
    ) -> openportal.ProjectMapping:
        if managed_project.project is None:
            managed_project.set_project(existing_project)
        elif managed_project.project != existing_project:
            # This is a bug - we should not have a ManagedProject with a different project
            logger.error(
                f"ManagedProject {managed_project} already has a project {managed_project.project}, but we are trying to attach {existing_project}"
            )
            raise exceptions.OpenPortalError(
                f"ManagedProject {managed_project} already has a project {managed_project.project}, but we are trying to attach {existing_project}"
            )

        identifier = managed_project.get_remote_identifier()

        if identifier is None:
            # This is a bug - we should not have a ManagedProject without an identifier
            logger.error(f"{managed_project} does not have an identifier set.")
            managed_project.reject(
                utils.get_openportal_robot(),
                f"{managed_project} does not have an identifier set.",
            )
            raise exceptions.ManagedProjectRejectedError()

        # Attached above when it was missing.
        project = cast(structure_models.Project, managed_project.project)

        if project.is_expired or project.is_removed:
            # any changes to this project are now not allowed - this is rejected
            logger.warning(
                f"{identifier} is expired or removed, cannot create project."
            )
            managed_project.reject(
                utils.get_openportal_robot(),
                f"{identifier} is expired or removed, cannot create project.",
            )
            raise exceptions.ManagedProjectRejectedError()

        # we have already created this project, so we can just return the mapping - check
        # there the project details are in agreement with the existing project
        if managed_project.details is None:
            # This is a bug
            logger.warning(
                f"Details for {identifier} are None, but the project already exists."
            )
            managed_project.reject(
                utils.get_openportal_robot(),
                f"{identifier} details are None, but the project already exists.",
            )
            raise exceptions.ManagedProjectRejectedError()

        if managed_project.local_identifier is None:
            self._get_local_identifier(managed_project)

        return managed_project.get_mapping()

    def _get_local_identifier(self, managed_project: models.ManagedProject):
        # Now create a unique shortname for this project using
        # the generator from the project class
        if managed_project is None:
            raise exceptions.ManagedProjectRejectedError(
                f"ManagedProject {managed_project} is None - cannot generate local identifier"
            )

        waldur_project = managed_project.project
        project_template = managed_project.get_project_template()

        if waldur_project is None:
            logger.error(
                f"ManagedProject {managed_project} does not have a project set."
            )
            managed_project.reject(
                utils.get_openportal_robot(),
                f"ManagedProject {managed_project} does not have a project set.",
            )
            raise exceptions.ManagedProjectRejectedError()

        project_info, created = models.ProjectInfo.objects.get_or_create(
            project=waldur_project,
        )

        if project_info.has_shortname():
            shortname = project_info.get_shortname()
        else:
            project_template = managed_project.get_project_template()

            if project_template is None:
                logger.error(
                    f"Project class is not set for project {managed_project.project}"
                )
                managed_project.reject(
                    utils.get_openportal_robot(),
                    f"Project class is not set for project {managed_project.project}",
                )
                raise exceptions.ManagedProjectRejectedError()

            generator = project_template.get_generator()

            if generator is None:
                logger.error(
                    f"Project class {project_template} does not have a generator set."
                )
                managed_project.reject(
                    utils.get_openportal_robot(),
                    f"Project class {project_template} does not have a generator set.",
                )
                raise exceptions.ManagedProjectRejectedError()

            shortname = project_info.generate_shortname(generator)

        managed_project.local_identifier = str(
            self._to_local_project_identifier(shortname)
        )
        managed_project.save()

    def _link_existing_project(self, managed_project: models.ManagedProject):
        if managed_project.project is not None:
            # This project already exists - nothing to do?
            return

        identifier = managed_project.get_remote_identifier()
        project_template: models.ProjectTemplate | None = (
            managed_project.project_template
        )
        details: openportal.AwardDetails = managed_project.get_details()

        if identifier is None or project_template is None or details is None:
            # This is a bug - we should not have a ManagedProject without a project class
            logger.error(f"{managed_project} is in an invalid state.")
            managed_project.reject(
                utils.get_openportal_robot(),
                f"{managed_project} is in an invalid state - project class or customer is not set.",
            )
            raise exceptions.ManagedProjectRejectedError(
                f"{managed_project} is in an invalid state - project class or customer is not set."
            )

        if project_template.customer is None:
            managed_project.reject(
                utils.get_openportal_robot(),
                f"Project class {project_template} does not have a customer set.",
            )
            logger.warning(
                f"Project class {project_template} does not have a customer set."
            )
            raise exceptions.ManagedProjectRejectedError(
                f"Project class {project_template} does not have a customer set."
            )

        customer = project_template.customer

        existing_projects = structure_models.Project.objects.filter(
            customer=customer,
            name=str(details.name).strip(),
        )

        orphaned_existing_project = None

        for existing_project in existing_projects:
            # check if this project already has a ManagedProject for any destination
            try:
                existing_managed_project = models.ManagedProject.objects.get(
                    project=existing_project,
                )
                logger.debug(
                    f"Found existing ManagedProject {existing_managed_project} for project {existing_project}"
                )
            except models.ManagedProject.DoesNotExist:
                logger.debug(
                    f"Found existing project {existing_project} without a ManagedProject"
                )

                if not (existing_project.is_expired or existing_project.is_removed):
                    # this project is not expired or removed, so we can use it
                    # as an orphaned project
                    logger.debug(
                        f"Using existing project {existing_project} for identifier {identifier}"
                    )
                    orphaned_existing_project = existing_project
                    break

        if orphaned_existing_project:
            # We have found an existing project that does not have a ManagedProject
            # associated with it. This means that the project was created in the
            # customer, but not managed by OpenPortal.
            logger.debug(
                f"Using orphaned existing project {orphaned_existing_project} for identifier {identifier}"
            )

            # We can now attach this project to the ManagedProject
            self._attach_existing_project(managed_project, orphaned_existing_project)

            if managed_project.is_rejected():
                raise exceptions.ManagedProjectRejectedError()
            else:
                # We need to ask the site admin to approve this connection
                managed_project.set_needs_approval(
                    True,
                    comment=f"Project '{orphaned_existing_project}' already exists in customer '{customer}' and is being attached to '{managed_project}'.",
                )
                raise exceptions.ManagedProjectPendingError()

    def _create_local_project(self, managed_project: models.ManagedProject):
        if managed_project.project is not None:
            # This project already exists - nothing to do?
            return

        today = date.today()
        end_date = managed_project.get_details().end_date

        if end_date is not None and end_date <= today:
            raise exceptions.ManagedProjectRejectedError(
                f"End date {end_date} is today or in the past - cannot create a new project!"
            )

        identifier = managed_project.get_remote_identifier()
        project_template: models.ProjectTemplate | None = (
            managed_project.project_template
        )
        details: openportal.AwardDetails = managed_project.get_details()

        if identifier is None or project_template is None or details is None:
            # This is a bug - we should not have a ManagedProject without a project class
            logger.error(f"{managed_project} is in an invalid state.")
            managed_project.reject(
                utils.get_openportal_robot(),
                f"{managed_project} is in an invalid state - project class or customer is not set.",
            )
            raise exceptions.ManagedProjectRejectedError()

        # get the customer (organisation) in which the project should be created
        if project_template.customer is None:
            managed_project.reject(
                utils.get_openportal_robot(),
                f"Project class {project_template} does not have a customer set.",
            )
            logger.warning(
                f"Project class {project_template} does not have a customer set."
            )
            raise exceptions.ManagedProjectRejectedError()

        customer = project_template.customer

        # make sure to try to link an existing project first
        self._link_existing_project(managed_project)

        # now get a generator for the project shortname
        generator = project_template.get_generator()

        if not generator:
            managed_project.reject(
                utils.get_openportal_robot(),
                f"Project class {project_template} does not have a generator.",
            )
            logger.warning(
                f"Project class {project_template} does not have a generator."
            )
            raise exceptions.ManagedProjectRejectedError()

        # at a minimum, we need to know the name of the project
        if details.name is None:
            managed_project.reject(
                utils.get_openportal_robot(),
                f"Project name is not set for project {details}",
            )
            logger.warning(f"Project name is not set for project {details}")
            raise exceptions.ManagedProjectRejectedError()

        project_name = str(details.name).strip()

        if len(project_name) == 0:
            managed_project.reject(
                utils.get_openportal_robot(),
                f"Project name is empty for project {identifier}",
            )
            logger.warning(f"Project name is empty for project {identifier}")
            raise exceptions.ManagedProjectRejectedError()

        # create the project in the customer
        waldur_project = structure_models.Project.objects.create(
            name=project_name,
            customer=customer,
        )

        managed_project.set_project(waldur_project)
        self._get_local_identifier(managed_project)

    def create_award(
        self,
        identifier: openportal.ProjectIdentifier,
        details: openportal.AwardDetails,
        force_request_approval: bool = False,
    ) -> openportal.ProjectMapping:
        """
        Create an award in OpenPortal with the given identifier and details.
        This returns the mapping from the identifier in the requesting portal
        to the OpenPortal project identifier used internally.
        """
        logger.debug(f"Creating project {identifier} with details {details}")

        if not isinstance(identifier, openportal.ProjectIdentifier):
            raise exceptions.ManagedProjectRejectedError(
                f"Invalid project identifier: {identifier}"
            )

        if not isinstance(details, openportal.AwardDetails):
            raise exceptions.ManagedProjectRejectedError(
                f"Invalid project details: {details}"
            )

        if self.destination() is None:
            raise exceptions.ManagedProjectRejectedError(
                "Board is not connected to a destination"
            )

        today = date.today()

        if details.end_date is not None:
            is_new = not models.ManagedProject.objects.filter(
                destination=str(self.destination()), identifier=str(identifier)
            ).exists()
            # A new award must still have time to run: one ending today or
            # earlier could never be approved, so it would wait forever. An
            # existing award keeps the grace allowance, so it can be extended.
            if is_new and details.end_date <= today:
                raise exceptions.ManagedProjectRejectedError(
                    f"End date {details.end_date} is not in the future"
                )
            if details.end_date + timedelta(days=PROJECT_GRACE_PERIOD_DAYS) < today:
                raise exceptions.ManagedProjectRejectedError(
                    f"End date {details.end_date} is in the past"
                )

        # Get (or create) the ManagedProject for the given project identifier
        managed_project, created = models.ManagedProject.objects.get_or_create(
            destination=str(self.destination()),
            identifier=str(identifier),
            defaults={
                "details": json.loads(str(details)),
                "local_identifier": None,
                "project_template": None,
                "project": None,
                "state": ReviewStates.DRAFT,
                "reviewed_by": None,
                "reviewed_at": None,
                "review_comment": None,
            },
        )

        if created:
            logger.debug(
                f"Created new ManagedProject for identifier {identifier} in {self.destination()}: {managed_project}"
            )
            models.ManagedProjectAuditEntry.record(
                managed_project,
                models.ManagedProjectAuditEventType.CREATED,
                new_details=json.loads(str(details)),
            )
        else:
            logger.debug(
                f"Retrieved existing ManagedProject for identifier {identifier} in {self.destination()}: {managed_project}"
            )

        # get the project class of this project
        project_template = self._get_project_template(managed_project, details)

        if project_template is None:
            # This is a bug - we should not have a ManagedProject without a project class
            logger.error(f"{identifier} does not have a project class set")
            models.ManagedProjectAuditEntry.record(
                managed_project,
                models.ManagedProjectAuditEventType.DELETED,
                note=f"Deleted: no project class could be resolved for {identifier}",
            )
            managed_project.delete()

            raise exceptions.ManagedProjectRejectedError(
                f"{identifier} does not have a project class set"
            )

        if details.allocation is not None:
            credits = decimal.Decimal(
                project_template.convert_to_credits(details.allocation)
            )

            if project_template.action_is_rejected(allocation=float(credits)):
                logger.info(
                    f"{identifier} with class {project_template} is rejected as the allocation exceeds the limit."
                )

                # We should update the project details to reflect the sent state
                managed_project.set_details(managed_project.merge_details(details))

                managed_project.reject(
                    utils.get_openportal_robot(),
                    f"{identifier} is rejected as allocation exceeds the limit.",
                )
                raise exceptions.ManagedProjectRejectedError()

        # Try to link an existing project first
        self._link_existing_project(managed_project)

        if force_request_approval:
            if not managed_project.is_rejected():
                # If the project is not rejected, we need to set it to needs approval
                logger.info(
                    f"Project {identifier} requires approval for creation due to force_request_approval"
                )
                managed_project.set_needs_approval()

        # We can't do anything if the project is pending approval or canceled
        if managed_project.is_pending():
            logger.warning(f"{identifier} is pending approval!")
            # We should update the project details to reflect the sent state
            managed_project.set_details(managed_project.merge_details(details))
            raise exceptions.ManagedProjectPendingError()
        elif managed_project.is_canceled():
            logger.warning(f"{identifier} is canceled!")
            # We should update the project details to reflect the sent state
            managed_project.set_details(managed_project.merge_details(details))
            raise exceptions.ManagedProjectRejectedError("The project is canceled.")
        elif managed_project.is_rejected():
            logger.warning(f"{identifier} is rejected!")
            # We should update the project details to reflect the sent state
            managed_project.set_details(managed_project.merge_details(details))
            raise exceptions.ManagedProjectRejectedError()

        if (
            project_template.action_needs_approval()
            and not managed_project.is_approved()
        ):
            # We need to approve creation requests for this project class
            logger.info(
                f"Project {identifier} with class {managed_project.project_template} requires approval for project creation"
            )
            managed_project.set_needs_approval()

            # We should update the project details to reflect the sent state
            managed_project.set_details(managed_project.merge_details(details))

            # Here you would typically send a notification to the admin or
            # the person responsible for approving project creation requests.
            # For now, we will just raise an error to indicate that approval is needed.
            raise exceptions.ManagedProjectPendingError()
        elif not managed_project.is_approved():
            # If the project class does not require approval, we can proceed
            logger.info(
                f"Project {identifier} with class {managed_project.project_template} does not require approval for project creation."
            )
            managed_project.set_needs_approval(False)

        if managed_project.project is not None:
            return self._attach_existing_project(
                managed_project, managed_project.project
            )

        self._create_local_project(managed_project)

        # now force an update of the project details
        return self.update_award(
            identifier=identifier,
            new_details=details,
        )

    def update_award(
        self,
        identifier: openportal.ProjectIdentifier,
        new_details: openportal.AwardDetails,
        force_approve: bool = False,
        max_approved_credits: decimal.Decimal | None = None,
    ) -> openportal.ProjectMapping:
        """
        Update an award in OpenPortal with the given identifier and details.
        This returns the mapping from the identifier in the requesting portal
        to the OpenPortal project identifier used internally.

        force_approve applies an allocation increase without review, up to
        max_approved_credits when that is given: the figure a reviewer
        approved. An increase the awarding portal sent after that approval,
        above it, waits for review again.
        """
        logger.debug(f"Updating project {identifier} with details {new_details}")

        if not isinstance(identifier, openportal.ProjectIdentifier):
            raise exceptions.ManagedProjectRejectedError(
                f"Invalid project identifier: {identifier}"
            )

        if not isinstance(new_details, openportal.AwardDetails):
            raise exceptions.ManagedProjectRejectedError(
                f"Invalid project details: {new_details}"
            )

        today = date.today()

        expired_end_date = (
            new_details.end_date is not None
            and new_details.end_date + timedelta(days=PROJECT_GRACE_PERIOD_DAYS) < today
        )

        # Get the ManagedProject for this identifier, which must already exist
        try:
            managed_project = models.ManagedProject.objects.get(
                identifier=str(identifier),
                destination=str(self.destination()),
            )
        except models.ManagedProject.DoesNotExist:
            logger.warning(
                f"ManagedProject for identifier {identifier} and destination {self.destination()} does not exist - recreating."
            )

            if new_details.end_date is not None and new_details.end_date <= today:
                # no point recreating an award that has already ended: it
                # could never be approved, so it would wait forever
                raise exceptions.ManagedProjectRejectedError(
                    f"End date {new_details.end_date} is not in the future - cannot create project."
                )

            # recreate the project, but make sure to ask for approval
            # so that the site admin can reject this request
            return self.create_award(
                identifier=identifier, details=new_details, force_request_approval=True
            )

        if expired_end_date:
            # update the details
            managed_project.set_details(managed_project.merge_details(new_details))

            managed_project.reject(
                utils.get_openportal_robot(),
                f"{identifier} is rejected as the end date is in the past.",
            )

            raise exceptions.ManagedProjectRejectedError()

        project_template = managed_project.get_project_template()

        if project_template is None:
            # This is a bug - we should not have a ManagedProject without a project class
            logger.error(
                f"{identifier} does not have a project class set. Cannot update project."
            )
            models.ManagedProjectAuditEntry.record(
                managed_project,
                models.ManagedProjectAuditEventType.DELETED,
                note=f"Deleted: no project class set for {identifier}, cannot update",
            )
            managed_project.delete()
            raise exceptions.ManagedProjectRejectedError(
                f"{identifier} does not have a project class set"
            )

        # A live award gets every change applied; only an allocation increase
        # waits for review, or is refused when over the template's maximum
        # (below). Anything else keeps the checks here.
        is_live = is_live_award(managed_project)

        if new_details.allocation is not None and not is_live:
            credits = decimal.Decimal(
                project_template.convert_to_credits(new_details.allocation)
            )

            if project_template.action_is_rejected(allocation=float(credits)):
                logger.info(
                    f"{identifier} with class {project_template} is rejected as the allocation exceeds the limit."
                )

                # Save the merged details so can debug
                new_details = managed_project.merge_details(new_details)
                managed_project.set_details(new_details)

                managed_project.reject(
                    utils.get_openportal_robot(),
                    f"{identifier} is rejected as allocation exceeds the limit.",
                )
                raise exceptions.ManagedProjectRejectedError()

        if (
            not is_live
            and project_template.action_needs_approval()
            and not managed_project.is_approved()
        ):
            logger.info(
                f"{identifier} with class {project_template} requires approval for project updates."
            )

            # Make sure to save the updated request
            managed_project.set_details(managed_project.merge_details(new_details))

            managed_project.set_needs_approval()

            raise exceptions.ManagedProjectPendingError()

        # We can't do anything if the project is pending approval or canceled
        if managed_project.is_pending() and not is_live:
            logger.warning(f"{identifier} is pending approval!")

            # We should update the project details to reflect the sent state
            managed_project.set_details(managed_project.merge_details(new_details))

            raise exceptions.ManagedProjectPendingError()
        elif managed_project.is_canceled():
            logger.warning(f"{identifier} is canceled!")

            # We should update the project details to reflect the sent state
            managed_project.set_details(managed_project.merge_details(new_details))

            raise exceptions.ManagedProjectRejectedError("The project is canceled.")
        elif managed_project.is_rejected():
            logger.warning(f"{identifier} is rejected!")

            # We should update the project details to reflect the sent state
            managed_project.set_details(managed_project.merge_details(new_details))

            raise exceptions.ManagedProjectRejectedError()

        if managed_project.project is None:
            # we actually need to create the project
            logger.warning(
                f"ManagedProject {managed_project} does not have an associated project, creating a new one."
            )
            self._create_local_project(managed_project)

        # Always reject updates to removed projects
        # _create_local_project sets it or raises.
        project = cast(structure_models.Project, managed_project.project)
        if project.is_removed:
            managed_project.reject(
                utils.get_openportal_robot(),
                f"{identifier} is removed, cannot update project.",
            )
            logger.warning(f"{identifier} is removed, cannot update project.")

            # We should update the project details to reflect the sent state
            managed_project.set_details(managed_project.merge_details(new_details))

            raise exceptions.ManagedProjectRejectedError()

        # Check if trying to reactivate with a future end_date
        is_reactivating = (
            new_details.end_date is not None
            and new_details.end_date >= timezone.now().date()
        )

        # Reject updates for expired projects unless still in grace period or reactivating
        if (
            project.is_expired
            and not project.is_in_grace_period
            and not is_reactivating
        ):
            managed_project.reject(
                utils.get_openportal_robot(),
                f"{identifier} is expired, cannot update project.",
            )

            # We should update the project details to reflect the sent state
            managed_project.set_details(managed_project.merge_details(new_details))

            logger.warning(f"{identifier} is expired, cannot update project.")
            raise exceptions.ManagedProjectRejectedError()

        if managed_project.local_identifier is None:
            logger.warning(
                f"ManagedProject {managed_project} does not have a local identifier, copying from the Project."
            )
            self._get_local_identifier(managed_project)

        # get the project being managed
        project = cast(structure_models.Project, managed_project.project)

        # merge in the new details
        logger.debug(f"Merging new details into project {identifier}: {new_details}")
        details = managed_project.merge_details(new_details)
        managed_project.set_details(details)

        # We still go through and check everything, in case the
        # project has moved away from the requested details
        # (or previous syncs failed to complete)
        update_fields = []

        if details.name is not None:
            if details.name != project.name:
                logger.debug(
                    f"Updating project name from {project.name} to {details.name}"
                )
                project.name = details.name
                update_fields.append("name")

        if details.description is not None:
            if details.description != project.description:
                logger.debug(
                    f"Updating project description from {project.description} to {details.description}"
                )
                project.description = details.description
                update_fields.append("description")

        if details.start_date is not None:
            if details.start_date != project.start_date:
                logger.debug(
                    f"Updating project start date from {project.start_date} to {details.start_date}"
                )
                project.start_date = details.start_date
                update_fields.append("start_date")

        if details.end_date is not None:
            if details.end_date != project.end_date:
                logger.debug(
                    f"Updating project end date from {project.end_date} to {details.end_date}"
                )
                project.end_date = details.end_date
                update_fields.append("end_date")

        if len(update_fields) > 0:
            logger.debug(
                f"Updating project {identifier} with fields: {', '.join(update_fields)}"
            )
            project.save(update_fields=update_fields)

        if (
            project.is_expired and not project.is_in_grace_period
        ) or project.is_removed:
            # we can't make any further changes to this project - return an error
            managed_project.reject(
                utils.get_openportal_robot(),
                f"{identifier} is expired or removed, cannot update project.",
            )
            logger.warning(
                f"{identifier} is expired or removed, cannot update project."
            )
            raise exceptions.ManagedProjectRejectedError()

        # The credits of an increase that has to wait for a reviewer. An
        # update that says nothing about the allocation leaves a waiting
        # increase waiting.
        pending_increase = (
            managed_project.pending_allocation
            if details.allocation is None and not force_approve
            else None
        )

        # The credits of an increase over the template's maximum, refused
        # while the rest of the update to a live award is applied.
        refused_increase = None

        if details.allocation is not None:
            new_credits = decimal.Decimal(
                project_template.convert_to_credits(details.allocation)
            )
            current_credits = utils.get_project_credits(project)

            if new_credits < decimal.Decimal(0.0):
                new_credits = decimal.Decimal(0.0)

            # Compare in credits at the precision they are stored with.
            new_rounded = round_credits(new_credits)
            current_rounded = round_credits(current_credits)

            if managed_project.approved_credits is None:
                # First sync since approval was tracked: what the project has
                # now is what was approved.
                managed_project.approved_credits = current_rounded
                managed_project.save(update_fields=["approved_credits"])
            approved_credits = cast(decimal.Decimal, managed_project.approved_credits)

            if new_rounded != current_rounded:
                logger.debug(
                    f"Allocation for project {identifier} has changed from {current_credits} to {new_credits}"
                )

                # check that we approve this allocation change
                if project_template.action_is_rejected(
                    allocation=float(new_credits)
                ) and not (is_live and new_rounded < current_rounded):
                    if is_live:
                        # Over the maximum: only the increase is refused. The
                        # running award keeps its credits and every other
                        # change is applied; the awarding portal is answered
                        # with a rejection of this update once that is done.
                        logger.info(
                            f"{identifier} with class {project_template}: allocation "
                            f"increase to {new_rounded} credits exceeds the limit - "
                            "refused, every other change is applied."
                        )
                        refused_increase = new_rounded
                    else:
                        logger.debug(
                            f"{identifier} with class {project_template} is rejected as the allocation exceeds the limit."
                        )
                        managed_project.reject(
                            utils.get_openportal_robot(),
                            f"{identifier} is rejected as allocation exceeds the limit.",
                        )
                        raise exceptions.ManagedProjectRejectedError()

                # Only an increase of at least ALLOCATION_REVIEW_THRESHOLD over
                # the credits last approved needs review. Measuring against
                # the approved level, not the current one, stops a run of
                # small increases adding up to an unreviewed large one.
                needs_approval = project_template.action_needs_approval(
                    allocation=float(new_credits)
                )
                # A reviewer's approval covers the figure they approved, and
                # no more: the awarding portal may have raised it since.
                force_approved = force_approve and (
                    max_approved_credits is None
                    or new_rounded <= round_credits(max_approved_credits)
                )
                needs_review = (
                    not force_approved
                    and new_rounded > current_rounded
                    and new_rounded - approved_credits >= ALLOCATION_REVIEW_THRESHOLD
                    and needs_approval
                )

                if refused_increase is not None:
                    # Later updates that omit the allocation must not claim
                    # the refused figure again.
                    managed_project.reset_allocation_to_project_credits()
                    models.ManagedProjectAuditEntry.record(
                        managed_project,
                        models.ManagedProjectAuditEventType.DETAILS_UPDATED,
                        note=(
                            f"Allocation increase to "
                            f"{_format_credits(refused_increase)} credits was "
                            "refused: it exceeds the maximum credit limit. "
                            "Every other change was applied."
                        ),
                        skip_repeat=True,
                    )
                elif needs_review:
                    logger.info(
                        f"{identifier} with class {project_template} requires approval for "
                        f"the allocation increase from {current_rounded} to {new_rounded} credits."
                    )
                    pending_increase = new_rounded
                else:
                    logger.debug(
                        f"Setting allocation {details.allocation} for project {identifier}"
                    )

                    # don't set credits for project's in the grace period
                    if project.is_in_grace_period:
                        # The merged details were already saved above and now claim
                        # an allocation the project does not have, so say so rather
                        # than letting the two diverge silently.
                        logger.warning(
                            f"Project {identifier} is in its grace period (until "
                            f"{project.end_date_with_grace}) - recorded allocation "
                            f"{details.allocation} but leaving credits at "
                            f"{current_credits}."
                        )
                        models.ManagedProjectAuditEntry.record(
                            managed_project,
                            models.ManagedProjectAuditEventType.DETAILS_UPDATED,
                            note=(
                                f"Allocation change to {details.allocation} was not "
                                f"applied: project is in its grace period."
                            ),
                            # Credits stay unchanged in grace, so every resend
                            # lands here again: one note until something changes.
                            skip_repeat=True,
                        )
                    else:
                        try:
                            utils.set_project_credits(project, new_credits)
                        except Exception as e:
                            logger.error(
                                f"Failed to set allocation for project {identifier}: {e}"
                            )
                            managed_project.reject(
                                utils.get_openportal_robot(),
                                f"Failed to set allocation for project: {e}",
                            )
                            raise exceptions.ManagedProjectRejectedError(
                                f"Failed to set allocation for project: {e}"
                            )

                    # An increase approved by a reviewer, or within the
                    # approval limit, is the new baseline. One applied only
                    # because it is under the review threshold is not.
                    if (force_approved or not needs_approval) and (
                        new_rounded > approved_credits
                    ):
                        managed_project.approved_credits = new_rounded
                        managed_project.save(update_fields=["approved_credits"])

        if pending_increase is not None:
            comment = (
                f"Allocation increase to {_format_credits(pending_increase)} "
                f"credits (approved: "
                f"{_format_credits(managed_project.approved_credits)}) "
                "needs approval."
            )
            if managed_project.pending_allocation != pending_increase:
                managed_project.pending_allocation = pending_increase
                managed_project.save(update_fields=["pending_allocation"])
                models.ManagedProjectAuditEntry.record(
                    managed_project,
                    models.ManagedProjectAuditEventType.DETAILS_UPDATED,
                    note=f"{comment} Every other change was applied.",
                    skip_repeat=True,
                )
            if managed_project.is_pending():
                # Already waiting, possibly for a different figure: say
                # which increase the reviewer is approving now.
                if managed_project.review_comment != comment:
                    managed_project.review_comment = comment
                    managed_project.save(update_fields=["review_comment"])
            else:
                managed_project.set_needs_approval(comment=comment)
        elif managed_project.pending_allocation is not None:
            # The increase that was waiting has been approved, applied or
            # withdrawn: nothing else holds this live award.
            managed_project.pending_allocation = None
            managed_project.save(update_fields=["pending_allocation"])
            if managed_project.is_pending():
                managed_project.set_needs_approval(False)

        # Updating membership last, as we need to know the project is ok
        can_change_membership = details.can_change_membership()
        current_members = utils.get_project_members(project)

        if details.members is not None:
            can_change_roles = details.can_change_roles()

            # Add missing members; enforce roles only when we are authoritative.
            for email, role in details.members.items():
                # get_project_members() keys on the normalised address, so the
                # incoming address has to be normalised the same way before it
                # can be matched against an existing membership.
                email = str(email).strip().lower()

                try:
                    local_role = project_template.get_local_role_for(role)
                except Exception:
                    local_role = None

                if local_role is None:
                    logger.error(
                        f"No matching local role for '{role}' in {project_template} "
                        f"— skipping member {email}."
                    )
                    continue

                existing_role_name = current_members.get(email, None)

                if existing_role_name is None:
                    # Not a member yet — add regardless of control settings.
                    # How they are added is a site policy: invite them and let
                    # them accept, or grant the role outright. Either way the
                    # pending state is reported back to the sending portal as
                    # membership, so the award converges now rather than
                    # whenever the user gets round to acting on it.
                    try:
                        if (
                            MembershipSyncSettings.load().mode
                            == MembershipSyncModes.DIRECT
                        ):
                            utils.set_project_member_role(
                                project=project,
                                email=email,
                                role=local_role,
                                is_existing_member=False,
                            )
                        else:
                            utils.invite_user_to_project(
                                project=project,
                                email=email,
                                role=local_role,
                                send_email=True,
                            )
                    except ValidationError as e:
                        # One member failing the role rules is not a reason to
                        # abandon the rest of the award.
                        logger.error(
                            f"Cannot add {email} to project {project} "
                            f"with role {local_role.name}: {e}"
                        )
                        continue
                elif not can_change_roles and existing_role_name != local_role.name:
                    # Member exists with wrong role and we are authoritative on roles.
                    utils.set_project_member_role(
                        project=project,
                        email=email,
                        role=local_role,
                        is_existing_member=True,
                    )

            # Remove members absent from the authoritative list.  Only done
            # when the sender owns membership AND actually sent a list:
            # members=None means "do not manage membership" and must never be
            # read as an empty authoritative list, or every member of the
            # project would be revoked by a partial update.
            if not can_change_membership:
                incoming_emails = {
                    str(e).strip().lower() for e in details.members.keys()
                }

                for email in list(current_members.keys()):
                    if email not in incoming_emails:
                        logger.info(
                            f"Removing {email} from project {project} "
                            f"(not in authoritative member list)."
                        )
                        utils.remove_project_member(project, email)

        if refused_increase is not None:
            # Everything else has been applied; only the increase is refused.
            # The award itself stays approved and keeps running.
            raise exceptions.ManagedProjectRejectedError(
                f"Allocation increase to {_format_credits(refused_increase)} "
                "credits exceeds the maximum credit limit and was not applied."
            )

        if pending_increase is not None:
            # Everything else has been applied; only the increase waits.
            raise exceptions.ManagedProjectPendingError()

        return managed_project.get_mapping()

    def remove_award(
        self, identifier: openportal.ProjectIdentifier
    ) -> openportal.ProjectMapping:
        """
        Remove an award in OpenPortal with the given identifier.
        This will delete the ManagedProject, but will not delete
        the project itself - this just severs the link between
        the remote portal and the site portal.
        """
        logger.info(f"Removing project {identifier}")

        if not isinstance(identifier, openportal.ProjectIdentifier):
            raise exceptions.OpenPortalError(
                f"Invalid project identifier: {identifier}"
            )

        # Get the ManagedProject for this identifier, which must already exist
        try:
            managed_project = models.ManagedProject.objects.get(
                identifier=str(identifier),
                destination=str(self.destination()),
            )
        except models.ManagedProject.DoesNotExist:
            logger.error(f"ManagedProject for identifier {identifier} does not exist.")
            raise exceptions.OpenPortalError(
                f"ManagedProject for identifier '{identifier}' does not exist"
            )

        # Record audit entry BEFORE deletion so the FK is still valid
        models.ManagedProjectAuditEntry.record(
            managed_project,
            models.ManagedProjectAuditEventType.DELETED,
            note=f"Deleted via delete_project for identifier '{identifier}'",
        )

        # Delete the ManagedProject
        managed_project.delete()

        # If the project was deleted, we can return None as there is no mapping anymore
        return openportal.ProjectMapping(f"{identifier}:None")

    def get_award(
        self, identifier: openportal.ProjectIdentifier
    ) -> openportal.AwardDetails:
        """
        Get an award from OpenPortal with the given identifier.
        This returns the details of the award, e.g. its name,
        description, members etc.
        """
        if not isinstance(identifier, openportal.ProjectIdentifier):
            raise exceptions.OpenPortalError(
                f"Invalid project identifier: {identifier}"
            )

        # Get the ManagedProject for this identifier, which must already exist
        try:
            managed_project = models.ManagedProject.objects.get(
                identifier=str(identifier),
                destination=str(self.destination()),
            )
        except models.ManagedProject.DoesNotExist:
            logger.error(f"ManagedProject for identifier {identifier} does not exist.")
            raise exceptions.OpenPortalError(
                f"ManagedProject for identifier '{identifier}' does not exist"
            )

        # Start from the stored AwardDetails — this is the canonical record of
        # what has been sent/received, including fields we don't manage locally
        # (allocation, breakdown, award/call links, etc.).
        details = managed_project.get_details()

        # Overlay live project fields, which may be more up-to-date than the
        # stored details if a pending update hasn't been pushed to the remote yet.
        project = managed_project.project
        if project is not None:
            if project.name is not None:
                details.name = str(project.name).strip()
            if project.description is not None:
                details.description = str(project.description).strip()
            if managed_project.project_template is not None:
                # The stub names the parameter `class`, which does not parse.
                details.project_template = openportal.ProjectTemplate(
                    # openportal stub names the parameter 'class', which does not parse.
                    managed_project.project_template.name,  # ty: ignore[too-many-positional-arguments]
                )
            if project.start_date is not None:
                details.start_date = project.start_date
            if project.end_date is not None:
                details.end_date = project.end_date

            # Merge in any project members not already listed in the stored
            # AwardDetails (e.g. users added after the last push).
            # Build a reverse mapping: Waldur role name → remote role name.
            reverse_role_mapping = {}
            if managed_project.project_template is not None:
                for (
                    remote_role,
                    local_role,
                ) in managed_project.project_template.get_role_mapping().items():
                    reverse_role_mapping[local_role.name] = remote_role

            for email, waldur_role_name in utils.get_project_members(project).items():
                remote_role = reverse_role_mapping.get(waldur_role_name, "unmapped")
                try:
                    details.add_member(email, remote_role)
                except Exception as e:
                    logger.error(
                        f"get_award {identifier}: could not add member {email!r} "
                        f"to award details — they will not appear on the remote portal: {e}"
                    )

            # Override allocation with the value inferred from current accounting,
            # which may differ from the stored AwardDetails if the request hasn't
            # been fully approved yet.
            if managed_project.project_template is not None:
                try:
                    actual_size = utils.infer_allocation_from_accounting(
                        project, silent=True
                    )
                    if actual_size is not None:
                        stored_allocation = details.allocation
                        if stored_allocation is not None and stored_allocation.units:
                            unit = stored_allocation.units
                        else:
                            units_mapping = managed_project.project_template.get_allocation_units_mapping()
                            unit = next(iter(units_mapping), None)

                        if unit is not None:
                            actual_allocation = (
                                openportal.Allocation.from_size_and_units(
                                    float(actual_size), unit
                                )
                            )
                            if stored_allocation != actual_allocation:
                                logger.info(
                                    f"get_award {identifier}: allocation differs — "
                                    f"stored={stored_allocation}, actual={actual_allocation}"
                                )
                            details.allocation = actual_allocation
                except Exception as e:
                    logger.warning(
                        f"get_award {identifier}: failed to calculate actual allocation: {e}"
                    )

        return details

    def refetch_award(
        self, identifier: openportal.ProjectIdentifier
    ) -> openportal.AwardDetails:
        """
        Fetch the current AwardDetails for the given project directly from the
        remote portal.  Unlike get_award(), which assembles details from local
        data to answer a remote query, this issues a live get_award command to
        the remote portal and returns whatever it currently holds.

        Raises exceptions.OpenPortalError on failure.
        """
        from .remoteclient import RemoteOpenPortalClient

        identifier = self._to_project_identifier(identifier)
        client = RemoteOpenPortalClient(
            instance_name=str(self.destination()),
            project_template=None,
        )
        try:
            return client.get_award(identifier)
        except exceptions.OpenPortalOtherError as e:
            if "Unknown command" in str(e):
                raise exceptions.OpenPortalUnsupportedCommandError(
                    f"get_award is not supported by the remote portal (older version): {e}"
                ) from e
            raise

    def get_projects(
        self, portal: openportal.PortalIdentifier
    ) -> list[openportal.ProjectMapping]:
        """
        Get all projects in OpenPortal for the given portal identifier.
        This returns a list of project mappings, which contain the
        identifier in the requesting portal and the OpenPortal project
        identifier used internally.
        """
        if not isinstance(portal, openportal.PortalIdentifier):
            raise exceptions.OpenPortalError(f"Invalid portal identifier: {portal}")

        mappings = []

        for project in models.ManagedProject.objects.filter(
            destination=str(self.destination())
        ):
            if not project.has_remote_identifier():
                continue

            remote_identifier = project.get_remote_identifier()

            if remote_identifier.portal_identifier != portal:
                # This project is not in the requested portal
                continue

            if project.has_local_identifier():
                mappings.append(project.get_mapping())
            else:
                mappings.append(openportal.ProjectMapping(f"{remote_identifier}:None"))

        return mappings

    def get_project_mapping(
        self, identifier: openportal.ProjectIdentifier
    ) -> openportal.ProjectMapping:
        """
        Get the mapping for a project in OpenPortal with the given identifier.
        This returns the mapping from the identifier in the requesting portal
        to the OpenPortal project identifier used internally.
        """
        if not isinstance(identifier, openportal.ProjectIdentifier):
            raise exceptions.OpenPortalError(
                f"Invalid project identifier: {identifier}"
            )

        # Get the ManagedProject for this identifier, which must already exist
        try:
            managed_project = models.ManagedProject.objects.get(
                identifier=str(identifier),
                destination=str(self.destination()),
            )
        except models.ManagedProject.DoesNotExist:
            logger.error(f"ManagedProject for identifier {identifier} does not exist.")
            raise exceptions.OpenPortalError(
                f"ManagedProject for identifier '{identifier}' does not exist"
            )

        if managed_project.project is None:
            logger.error(
                f"ManagedProject {managed_project} does not have an associated project."
            )
            raise exceptions.OpenPortalError(
                f"ManagedProject '{managed_project}' does not have an associated project"
            )

        project = managed_project.project

        if project.is_expired or project.is_removed:
            # we can't make any changes to this project - return an error
            logger.error(f"ManagedProject {managed_project} is expired or removed.")
            raise exceptions.OpenPortalError(
                f"ManagedProject '{managed_project}' is expired or removed"
            )

        return managed_project.get_mapping()

    def _get_cached_report_for_month(self, project, month: int, year: int):
        """
        Return a CachedProjectUsageReport-derived ProjectUsageReport for the given
        project, month, and year, or None if no cached data exists.

        Uses _identifiers_for_project_uuid to find all project identifiers,
        including cases where the Allocation has been deleted (slug-based fallback).
        Falls back to InvoiceItem if no cached reports are found.
        """
        from .filters import _identifiers_for_project_uuid

        project_identifiers = _identifiers_for_project_uuid(project.uuid)

        if not project_identifiers:
            return None

        cached_records = models.CachedProjectUsageReport.objects.filter(
            project_identifier__in=project_identifiers,
            year=year,
            month=month,
        )

        if not cached_records.exists():
            return None

        reports = [cr.get_report() for cr in cached_records]

        if len(reports) == 1:
            return reports[0]

        return openportal.ProjectUsageReport.combine(reports)

    def get_usage_report(
        self,
        identifier: openportal.ProjectIdentifier,
        date_range: openportal.DateRange,
    ) -> openportal.ProjectUsageReport:
        """
        Get a usage report for a project in OpenPortal for the given date range.
        This returns the usage report, which contains the usage data for the project.
        """
        if not isinstance(identifier, openportal.ProjectIdentifier):
            raise exceptions.OpenPortalError(
                f"Invalid project identifier: {identifier}"
            )

        if not isinstance(date_range, openportal.DateRange):
            raise exceptions.OpenPortalError(f"Invalid date range: {date_range}")

        # Get the ManagedProject for this identifier, which must already exist
        try:
            managed_project = models.ManagedProject.objects.get(
                identifier=str(identifier),
                destination=str(self.destination()),
            )
        except models.ManagedProject.DoesNotExist:
            logger.error(f"ManagedProject for identifier {identifier} does not exist.")
            raise exceptions.OpenPortalError(
                f"ManagedProject for identifier '{identifier}' does not exist"
            )

        if managed_project.project is None:
            logger.error(
                f"ManagedProject {managed_project} does not have an associated project."
            )
            raise exceptions.OpenPortalError(
                f"ManagedProject '{managed_project}' does not have an associated project"
            )

        project = managed_project.project

        if project.is_removed:
            # we can't make any changes to this project - return an error
            logger.error(f"ManagedProject {managed_project} is removed.")
            raise exceptions.OpenPortalError(
                f"ManagedProject '{managed_project}' is removed"
            )

        # Get the units we should report the usage in - this should be the
        # same unit as used for the project allocation
        details = managed_project.get_details()

        scale_factor = 1.0

        if details.allocation is not None:
            allocation_units = details.allocation.units

            if allocation_units is not None:
                template = managed_project.get_project_template()

                try:
                    scale_factor = template.get_allocation_mapping_for(allocation_units)
                except Exception as e:
                    logger.warning(
                        f"Failed to get the allocation mapping for {allocation_units} from template {template}: {e}"
                    )

        report: openportal.ProjectUsageReport = openportal.ProjectUsageReport(
            managed_project.get_remote_identifier(),
            unit=openportal.UsageUnit(usage_units.NODE_HOURS),
        )
        this_month = date.today().month
        this_year = date.today().year

        # Get the usage month by month
        for month_range in date_range.months:
            month = month_range.start_date.month
            year = month_range.start_date.year

            # Try to use CachedProjectUsageReport first, if all allocations
            # for this project are OpenPortal-managed with project identifiers
            cached = self._get_cached_report_for_month(project, month, year)

            if cached is not None:
                logger.debug(
                    f"Using cached usage report for project {project} for {month}/{year}"
                )

                # Build {UserIdentifier: email} map for remap_users.
                # resolve_useridentifiers works on strings; we keep the
                # original UserIdentifier objects to pass to remap_users.
                user_identifiers = cached.users
                uid_strings = [str(uid) for uid in user_identifiers]
                user_info_map = utils.resolve_useridentifiers(uid_strings)

                user_email_map = {}
                for uid in user_identifiers:
                    user_info = user_info_map.get(str(uid))
                    if user_info and user_info.get("email"):
                        user_email_map[uid] = user_info["email"]

                if user_email_map:
                    cached.remap_users(user_email_map)

                # remap_project updates the project identifier and rebuilds
                # all UserIdentifier keys so that report += cached succeeds.
                remote_id = managed_project.get_remote_identifier()
                cached.remap_project(remote_id)

                if year <= this_year and month < this_month and not cached.is_complete:
                    # this is a month in the past - we don't expect the usage to change
                    logger.warning(
                        f"Cached usage report for project {project} for {month}/{year} is not marked complete, but this month is in the past. Will need to refetch in the future to get the completed report."
                    )

                # The stub says __iadd__ returns None; it returns the report.
                report += cached  # ty: ignore[invalid-assignment]
            else:
                # Fall back to building usage from InvoiceItem objects
                logger.debug(
                    f"Fetching invoice items for project {project} for {month}/{year}"
                )

                try:
                    invoice_items = invoice_models.InvoiceItem.objects.filter(
                        project=project, invoice__month=month, invoice__year=year
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to retrieve invoice items for project {project}: {e}"
                    )
                    invoice_items = []

                for invoice_item in invoice_items:
                    usage = float(invoice_item.price)

                    logger.debug(f"Invoice {invoice_item} : Usage {usage}")

                    if usage == 0:
                        continue
                    elif usage < 0:
                        # this is a credit, so can be safely ignored here
                        continue

                    # get the month and year of the usage
                    try:
                        invoice_month = invoice_item.invoice.month
                        invoice_year = invoice_item.invoice.year
                    except Exception:
                        logger.warning(
                            f"Invoice item {invoice_item} has no invoice month/year - skipping"
                        )
                        continue

                    if invoice_month is None or invoice_year is None:
                        logger.warning(
                            f"Invoice item {invoice_item} has no invoice month/year - skipping"
                        )
                        continue

                    if invoice_month < 1 or invoice_month > 12:
                        logger.warning(
                            f"Invoice item {invoice_item} has invalid month {invoice_month} - skipping"
                        )
                        continue

                    if invoice_month != month or invoice_year != year:
                        logger.warning(
                            f"Invoice item {invoice_item} has mismatched month/year - skipping"
                        )
                        continue

                    consumption_date = date(year=year, month=month, day=1)

                    # change the day to the first of the month
                    consumption_date = utils.get_first_day_of_month(consumption_date)

                    # But make sure that the consumption date fits within
                    # the date range - this is messy as we don't have day-based
                    # consumption from the invoice
                    if consumption_date < date_range.start_date:
                        consumption_date = date_range.start_date
                    elif consumption_date > date_range.end_date:
                        consumption_date = date_range.end_date

                    d = openportal.DailyProjectUsageReport()
                    d.add_unattributed_usage(openportal.Usage.from_hours(usage))

                    if year <= this_year and month < this_month:
                        # this is a month in the past - we don't expect the usage to change
                        d.set_complete()

                    report.add_report(consumption_date, d)

        if scale_factor is None or scale_factor <= 0:
            logger.warning(f"Invalid scale factor: {scale_factor}")
        else:
            # The report is in node-hours; the award may be in another unit.
            units = details.allocation.units if details.allocation else None
            report.convert(usage_units.get_usage_unit(units), scale_factor)

        # now filter the report to the requested date range
        return report.filter(date_range)

    def get_usage_reports(
        self, portal: openportal.PortalIdentifier, date_range: openportal.DateRange
    ) -> openportal.UsageReport:
        """
        Return a usage report that covers all of the projects managed by the
        specified portal.
        """
        if not isinstance(portal, openportal.PortalIdentifier):
            raise exceptions.OpenPortalError(f"Invalid portal identifier: {portal}")

        reports = []

        for project in models.ManagedProject.objects.filter(
            destination=str(self.destination())
        ):
            if not project.has_remote_identifier():
                continue

            remote_identifier = project.get_remote_identifier()

            if remote_identifier.portal_identifier != portal:
                # This project is not in the requested portal
                continue

            if project.has_local_identifier():
                reports.append(
                    self.get_usage_report(
                        identifier=remote_identifier,
                        date_range=date_range,
                    ).to_usage_report()
                )

        return openportal.UsageReport.combine(reports)

    def get_storage_report(
        self,
        identifier: openportal.ProjectIdentifier,
        date_range: openportal.DateRange,
    ) -> openportal.ProjectStorageReport:
        """
        Return the accumulated storage report for a managed project over the given
        date range.  Only CachedProjectStorageReport records are used — there is no
        InvoiceItem fallback, and no unit scaling.
        """
        if not isinstance(identifier, openportal.ProjectIdentifier):
            raise exceptions.OpenPortalError(
                f"Invalid project identifier: {identifier}"
            )

        if not isinstance(date_range, openportal.DateRange):
            raise exceptions.OpenPortalError(f"Invalid date range: {date_range}")

        logger.debug(
            f"Getting storage report for project {identifier} and date range {date_range}"
        )

        try:
            managed_project = models.ManagedProject.objects.get(
                identifier=str(identifier),
                destination=str(self.destination()),
            )
        except models.ManagedProject.DoesNotExist:
            raise exceptions.OpenPortalError(
                f"ManagedProject for identifier '{identifier}' does not exist"
            )

        if managed_project.project is None:
            raise exceptions.OpenPortalError(
                f"ManagedProject '{managed_project}' does not have an associated project"
            )

        project = managed_project.project

        if project.is_removed:
            raise exceptions.OpenPortalError(
                f"ManagedProject '{managed_project}' is removed"
            )

        from .filters import _identifiers_for_project_uuid

        project_identifiers = _identifiers_for_project_uuid(project.uuid)

        if not project_identifiers:
            raise exceptions.OpenPortalError(
                f"No project identifiers found for project {project}"
            )

        report: openportal.ProjectStorageReport = openportal.ProjectStorageReport(
            managed_project.get_remote_identifier()
        )

        # Get the storage month by month
        for month_range in date_range.months:
            month = month_range.start_date.month
            year = month_range.start_date.year

            cached_records = models.CachedProjectStorageReport.objects.filter(
                project_identifier__in=project_identifiers,
                year=year,
                month=month,
            )

            if not cached_records.exists():
                logger.debug(
                    f"No cached storage report for project {project}"
                    f" for {month}/{year} - skipping"
                )
                continue

            logger.debug(
                f"Using cached storage report for project {project} for {month}/{year}"
            )

            records = [cr.get_report() for cr in cached_records]
            monthly = (
                records[0]
                if len(records) == 1
                else openportal.ProjectStorageReport.combine(records)
            )

            # Remap unix usernames to email addresses
            user_identifiers = monthly.users
            uid_strings = [str(uid) for uid in user_identifiers]
            user_info_map = utils.resolve_useridentifiers(uid_strings)
            user_email_map = {}
            for uid in user_identifiers:
                user_info = user_info_map.get(str(uid))
                if user_info and user_info.get("email"):
                    user_email_map[uid] = user_info["email"]
            if user_email_map:
                monthly.remap_users(user_email_map)

            # remap_project updates the project identifier and rebuilds
            # all UserIdentifier keys so that report += monthly succeeds.
            monthly.remap_project(managed_project.get_remote_identifier())
            # The stub says __iadd__ returns None; it returns the report.
            report += monthly  # ty: ignore[invalid-assignment]

        # Filter to the exact requested date range (trims partial months
        # at either end of the requested range).
        return report.filter(date_range)

    def get_storage_reports(
        self, portal: openportal.PortalIdentifier, date_range: openportal.DateRange
    ) -> openportal.StorageReport:
        """
        Return a storage report that covers all of the projects managed by the
        specified portal.
        """
        if not isinstance(portal, openportal.PortalIdentifier):
            raise exceptions.OpenPortalError(f"Invalid portal identifier: {portal}")

        reports = []

        for project in models.ManagedProject.objects.filter(
            destination=str(self.destination())
        ):
            if not project.has_remote_identifier():
                continue

            remote_identifier = project.get_remote_identifier()

            if remote_identifier.portal_identifier != portal:
                # This project is not in the requested portal
                continue

            if project.has_local_identifier():
                reports.append(
                    self.get_storage_report(
                        identifier=remote_identifier,
                        date_range=date_range,
                    ).to_storage_report()
                )

        return openportal.StorageReport.combine(reports)

    def send_result(self, job: openportal.Job) -> None:
        """
        Send the result of a job back to OpenPortal.
        """
        logger.info(f"Sending result for job {_trim_job(job)}")

        if not isinstance(job, openportal.Job):
            raise exceptions.OpenPortalError(f"Invalid job: {job}")

        openportal.send_result(job)
