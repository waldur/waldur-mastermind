from typing import cast

from django.db import models
from django.db.models import Q, UniqueConstraint
from django.db.models import signals as django_signals
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMIntegerField, transition
from model_utils.managers import SoftDeletableManager
from model_utils.models import SoftDeletableModel, TimeStampedModel

from waldur_core.core import models as core_models
from waldur_core.core.models import User
from waldur_core.permissions.mixins import PermissionMixin
from waldur_core.permissions.utils import get_permissions
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.enums import ResourceStates


class ResourceProject(
    PermissionMixin,
    core_models.UuidMixin,
    core_models.NameMixin,
    core_models.ErrorMessageMixin,
    TimeStampedModel,
    SoftDeletableModel,
    structure_models.StructureLoggableMixin,
):
    """
    Sub-project within a resource.

    Represents a project-level entity within a resource (e.g., a Rancher project
    within a cluster resource). Enabled per-offering via the
    ``enable_resource_projects`` plugin option.
    """

    class States(ResourceStates):
        pass

    resource = models.ForeignKey(
        "marketplace.Resource",
        on_delete=models.CASCADE,
        related_name="projects",
    )
    description = models.TextField(blank=True, default="")
    backend_id = models.CharField(max_length=255, blank=True, default="")
    state = FSMIntegerField(
        default=States.CREATING,
        choices=States.CHOICES,
    )
    limits = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Dictionary mapping component types to quota values. "
            "Same format as Resource.limits."
        ),
    )
    current_usages = models.JSONField(
        default=dict,
        blank=True,
        help_text=_(
            "Dictionary mapping component types to current usage amounts. "
            "Populated by backend synchronization."
        ),
    )
    # Creation audit: who created the sub-project via the API. NULL for
    # rows predating the field or created by system paths.
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_resource_projects",
    )
    removed_date = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="removed_resource_projects",
    )
    # Snapshot of the active UserRoles at soft-delete time. Used by the
    # recover action to optionally recreate roles or send invitations.
    # Mirrors structure.Project.termination_metadata.
    termination_metadata = models.JSONField(null=True, blank=True)

    # Mirrors classic Project (waldur_core/structure/models.py): objects returns
    # all rows (including soft-removed) so audit/admin code can resolve them;
    # available_objects is the active-only manager that viewsets use.
    objects = models.Manager()
    available_objects = cast(models.Manager["ResourceProject"], SoftDeletableManager())

    def get_log_fields(self):
        return ("uuid", "name", "backend_id", "resource")

    class Meta:
        app_label = "marketplace"
        ordering = ["created", "id"]
        # Partial unique constraint: only enforce uniqueness for active rows so
        # a soft-deleted project can be recreated with the same name.
        constraints = [
            UniqueConstraint(
                fields=["resource", "name"],
                condition=Q(is_removed=False),
                name="uniq_active_resource_project_name_per_resource",
            ),
        ]
        # Default related-manager (e.g. resource.projects) returns all rows;
        # callers that want the active-only set should use
        # resource.projects(manager="available_objects").
        base_manager_name = "objects"

    class Permissions:
        customer_path = "resource__project__customer"
        project_path = "resource__project"

    @property
    def customer(self) -> structure_models.Customer:
        return self.resource.project.customer

    @property
    def project(self) -> structure_models.Project:
        return self.resource.project

    def __str__(self):
        return f"{self.name} ({self.resource})"

    @transition(
        field=state,
        source=[States.CREATING, States.UPDATING, States.ERRED],
        target=States.OK,
    )
    def set_state_ok(self):
        # ERRED is a valid source so a downstream operator (e.g.
        # waldur-site-agent's rancher-kc-crd plugin) can flip the RP
        # back to OK once a transient failure clears, without manual
        # intervention. Mirrors the Resource FSM (line ~1762) which
        # already allows the same recovery path.
        pass

    @transition(field=state, source="*", target=States.ERRED)
    def set_state_erred(self):
        pass

    @transition(
        field=state,
        source=States.OK,
        target=States.UPDATING,
    )
    def set_state_updating(self):
        pass

    @transition(
        field=state,
        source=States.OK,
        target=States.TERMINATING,
    )
    def set_state_terminating(self):
        pass

    @transition(
        field=state,
        source=States.TERMINATING,
        target=States.TERMINATED,
    )
    def set_state_terminated(self):
        pass

    def _soft_delete(self, using=None, terminated_by=None):
        """Soft-delete: capture+revoke roles, flag as removed, fire delete signals.

        Mirrors the classic Project soft-delete pattern (active roles snapshotted
        into termination_metadata then revoked, so the membership-changed signal
        fires and the helpdesk integration sees a clean turnover).
        """
        django_signals.pre_delete.send(
            sender=self.__class__, instance=self, using=using
        )

        active_roles = list(get_permissions(self))
        user_roles_data = [
            {
                "user_username": role.user.username,
                "user_first_name": role.user.first_name,
                "user_last_name": role.user.last_name,
                "user_email": role.user.email,
                "role_name": role.role.name,
                "created_by_username": role.created_by.username
                if role.created_by
                else None,
                "original_created": role.created.isoformat(),
                "original_expiration_time": role.expiration_time.isoformat()
                if role.expiration_time
                else None,
                "is_restored": False,
                "restored_at": None,
                "restored_by": None,
            }
            for role in active_roles
        ]
        if user_roles_data:
            self.termination_metadata = {
                "terminated_at": timezone.now().isoformat(),
                "terminated_by": terminated_by.username if terminated_by else None,
                "user_roles": user_roles_data,
            }
        for role in active_roles:
            role.revoke(
                current_user=terminated_by, reason="Resource project soft-delete"
            )

        self.is_removed = True
        self.removed_date = timezone.now()
        self.removed_by = terminated_by
        self.save(
            using=using,
            update_fields=[
                "is_removed",
                "removed_date",
                "removed_by",
                "termination_metadata",
            ],
        )
        django_signals.post_delete.send(
            sender=self.__class__, instance=self, using=using
        )

    def delete(self, using=None, soft=True, terminated_by=None, *args, **kwargs):
        """Soft delete by default; soft=False triggers a real DB delete."""
        if soft:
            self._soft_delete(using=using, terminated_by=terminated_by)
        else:
            return super(SoftDeletableModel, self).delete(using=using, *args, **kwargs)


class ResourceMemberSyncStatus(core_models.UuidMixin, TimeStampedModel):
    """Agent-reported propagation state of a single role grant.

    One row per (resource, user, scope, role name), written by the site
    agent via ``set_membership_sync_statuses``. The agent owns these rows
    and every report is complete: rows for grants it no longer lists are
    deleted, so a revoked grant's row cannot outlive the grant. Enabled per
    offering via the ``enable_membership_sync_status`` plugin option.

    A report writes only what changed, so an unchanged grant's row is left
    as it is: ``modified`` (TimeStampedModel) is when this grant's state
    last changed. When the agent last reported is
    ``ResourceMemberSyncReport.reported_at``.
    """

    class States:
        SYNCED = "synced"
        PENDING = "pending"
        MISSING_IN_IDP = "missing_in_idp"
        ERROR = "error"

        CHOICES = (
            (SYNCED, "Synced"),
            (PENDING, "Pending"),
            (MISSING_IN_IDP, "Missing in identity provider"),
            (ERROR, "Error"),
        )

    class ScopeTypes:
        RESOURCE = "resource"
        RESOURCE_PROJECT = "resource_project"

        CHOICES = (
            (RESOURCE, "Resource"),
            (RESOURCE_PROJECT, "Resource project"),
        )

    resource = models.ForeignKey(
        "marketplace.Resource",
        on_delete=models.CASCADE,
        related_name="member_sync_statuses",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="+",
    )
    scope_type = models.CharField(max_length=32, choices=ScopeTypes.CHOICES)
    resource_project = models.ForeignKey(
        ResourceProject,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="member_sync_statuses",
    )
    role_name = models.CharField(max_length=150)
    state = models.CharField(max_length=32, choices=States.CHOICES)
    message = models.TextField(blank=True, default="")

    class Meta:
        app_label = "marketplace"
        verbose_name = "Resource member sync status"
        verbose_name_plural = "Resource member sync statuses"
        indexes = [
            models.Index(fields=["resource", "user"]),
        ]

    def __str__(self):
        return f"{self.user.username} @ {self.resource.name} [{self.role_name}]: {self.state}"

    @property
    def report_key(self) -> tuple:
        """The grant this row reports on; a resource holds one row per key."""
        return (self.user_id, self.scope_type, self.resource_project_id, self.role_name)


class ResourceMemberSyncReport(models.Model):
    """When the site agent last reported a resource's member sync statuses.

    Kept apart from the status rows so that an unchanged report does not
    rewrite them, and apart from Resource so that a full ``Resource.save()``
    from a stale instance cannot roll it back.
    """

    resource = models.OneToOneField(
        "marketplace.Resource",
        on_delete=models.CASCADE,
        related_name="member_sync_report",
    )
    reported_at = models.DateTimeField()

    class Meta:
        app_label = "marketplace"
        verbose_name = "Resource member sync report"
        verbose_name_plural = "Resource member sync reports"

    def __str__(self):
        return f"{self.resource.name}: {self.reported_at}"
