from typing import TYPE_CHECKING, cast

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import Index, Q, UniqueConstraint
from django.db.models.functions import Lower
from django.utils.translation import gettext_lazy as _
from model_utils import FieldTracker
from model_utils.models import TimeStampedModel
from model_utils.tracker import FieldInstanceTracker

from waldur_core.core import models as core_models
from waldur_core.structure import models as structure_models

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager


class PosixIdPool(
    core_models.UuidMixin,
    core_models.DescribableMixin,
    TimeStampedModel,
):
    """
    POSIX UID/GID pool for a service provider (or a single offering override).

    A provider is one POSIX namespace: by default a single pool attached to the
    ServiceProvider supplies every UID and GID the provider hands out. An
    optional per-offering pool overrides the provider default for that offering
    (see :meth:`PosixIdPool.resolve`).

    Each pool carries two independent numeric namespaces — UID and GID — each
    with its own ``[min, max]`` bounds and a ``next`` high-water mark. A UID and
    a GID may legally share a number, so the two namespaces are never compared
    to each other; provider-wide non-overlap is enforced per namespace.

    Values are recorded in :class:`PosixIdentity`; consumers keep a projection of
    the allocated value in their ``backend_metadata`` so the GLAuth rendering and
    site-agent contracts stay unchanged.
    """

    if TYPE_CHECKING:
        # Reverse relations, which ty does not infer.
        identities: RelatedManager["PosixIdentity"]

    MIN_ID = 1000
    MAX_ID = 2**32 - 2

    service_provider = models.OneToOneField(
        "marketplace.ServiceProvider",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="posix_pool",
    )
    offering = models.OneToOneField(
        "marketplace.Offering",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="posix_pool",
    )
    # Each namespace (UID, GID) is optional but all-or-nothing: a pool may manage
    # UIDs only, GIDs only, or both. Managing only GIDs supports offerings whose
    # UIDs come from an external identity source (e.g. an OIDC claim) while their
    # project/role group GIDs are still allocated by Waldur.
    min_uid = models.BigIntegerField(null=True, blank=True)
    max_uid = models.BigIntegerField(null=True, blank=True)
    next_uid = models.BigIntegerField(null=True, blank=True)
    min_gid = models.BigIntegerField(null=True, blank=True)
    max_gid = models.BigIntegerField(null=True, blank=True)
    next_gid = models.BigIntegerField(null=True, blank=True)
    # Optional range reserved for provider project groups, so their GIDs do not
    # mix with users' primary GIDs. Values are still GIDs: they are recorded in
    # PosixIdentity.gid and must not overlap any GID range of the provider.
    # Without it, project groups draw from the GID range.
    min_group_gid = models.BigIntegerField(null=True, blank=True)
    max_group_gid = models.BigIntegerField(null=True, blank=True)
    next_group_gid = models.BigIntegerField(null=True, blank=True)

    class Meta:
        app_label = "marketplace"
        verbose_name = _("POSIX ID pool")
        verbose_name_plural = _("POSIX ID pools")
        constraints = [
            models.CheckConstraint(
                name="marketplace_posixidpool_exactly_one_scope",
                condition=(
                    Q(service_provider__isnull=False, offering__isnull=True)
                    | Q(service_provider__isnull=True, offering__isnull=False)
                ),
            ),
            # A namespace's three columns are all set or all null (all-or-nothing).
            models.CheckConstraint(
                name="marketplace_posixidpool_uid_all_or_nothing",
                condition=(
                    Q(min_uid__isnull=True, max_uid__isnull=True, next_uid__isnull=True)
                    | Q(
                        min_uid__isnull=False,
                        max_uid__isnull=False,
                        next_uid__isnull=False,
                    )
                ),
            ),
            models.CheckConstraint(
                name="marketplace_posixidpool_gid_all_or_nothing",
                condition=(
                    Q(min_gid__isnull=True, max_gid__isnull=True, next_gid__isnull=True)
                    | Q(
                        min_gid__isnull=False,
                        max_gid__isnull=False,
                        next_gid__isnull=False,
                    )
                ),
            ),
            models.CheckConstraint(
                name="marketplace_posixidpool_group_gid_all_or_nothing",
                condition=(
                    Q(
                        min_group_gid__isnull=True,
                        max_group_gid__isnull=True,
                        next_group_gid__isnull=True,
                    )
                    | Q(
                        min_group_gid__isnull=False,
                        max_group_gid__isnull=False,
                        next_group_gid__isnull=False,
                    )
                ),
            ),
            # At least one namespace must be managed.
            models.CheckConstraint(
                name="marketplace_posixidpool_at_least_one_namespace",
                condition=Q(min_uid__isnull=False) | Q(min_gid__isnull=False),
            ),
            # Bounds are only enforced for a managed namespace; the comparisons
            # evaluate to NULL (i.e. satisfied) when its columns are null.
            models.CheckConstraint(
                name="marketplace_posixidpool_uid_bounds",
                condition=Q(min_uid__gte=1000)
                & Q(min_uid__lte=models.F("max_uid"))
                & Q(max_uid__lte=2**32 - 2)
                & Q(next_uid__gte=models.F("min_uid"))
                & Q(next_uid__lte=models.F("max_uid") + 1),
            ),
            models.CheckConstraint(
                name="marketplace_posixidpool_gid_bounds",
                condition=Q(min_gid__gte=1000)
                & Q(min_gid__lte=models.F("max_gid"))
                & Q(max_gid__lte=2**32 - 2)
                & Q(next_gid__gte=models.F("min_gid"))
                & Q(next_gid__lte=models.F("max_gid") + 1),
            ),
            models.CheckConstraint(
                name="marketplace_posixidpool_group_gid_bounds",
                condition=Q(min_group_gid__gte=1000)
                & Q(min_group_gid__lte=models.F("max_group_gid"))
                & Q(max_group_gid__lte=2**32 - 2)
                & Q(next_group_gid__gte=models.F("min_group_gid"))
                & Q(next_group_gid__lte=models.F("max_group_gid") + 1),
            ),
        ]

    def __str__(self):
        scope = self.service_provider if self.service_provider_id else self.offering
        parts = []
        if self.min_uid is not None:
            parts.append(f"uid {self.min_uid}-{self.max_uid}")
        if self.min_gid is not None:
            parts.append(f"gid {self.min_gid}-{self.max_gid}")
        if self.min_group_gid is not None:
            parts.append(f"group gid {self.min_group_gid}-{self.max_group_gid}")
        return f"POSIX ID pool ({', '.join(parts)}) for {scope}"

    @classmethod
    def get_url_name(cls):
        return "marketplace-posix-id-pool"

    def manages(self, namespace: str) -> bool:
        """Whether this pool has the given range ('uid', 'gid' or 'group_gid')."""
        return getattr(self, f"min_{namespace}") is not None

    @property
    def customer(self) -> structure_models.Customer:
        if self.service_provider_id:
            return self.service_provider.customer
        return self.offering.customer

    @property
    def scope(self) -> str:
        return "service_provider" if self.service_provider_id else "offering"

    @classmethod
    def resolve(cls, offering) -> "PosixIdPool | None":
        """Most-specific pool for an offering: its own pool, else the provider's."""
        pool = cls.objects.filter(offering=offering).first()
        if pool is not None:
            return pool
        return cls.objects.filter(
            service_provider__customer_id=offering.customer_id
        ).first()

    def clean(self):
        from . import ids as posix_ids

        posix_ids.validate_pool(self)


class PosixIdentity(
    core_models.UuidMixin,
    TimeStampedModel,
):
    """
    Allocated POSIX identity for one principal, drawn from a :class:`PosixIdPool`.

    A principal is either a Waldur user (``user``) or a single non-user consumer
    row (``consumer``: RobotAccount, OfferingUserGroup or OfferingRoleGroup).
    Exactly one of the two is set. User and robot rows carry both a ``uid`` and a
    primary ``gid``; group rows carry only a ``gid``. This table is the source of
    truth; the values are mirrored into the consumer's ``backend_metadata`` for
    GLAuth and the site agent.

    A user identity is shared by every offering account of that user that
    resolves to the same pool, so one user has one UID and one primary GID per
    pool — the provider's LDAP tree sees a single consistent entry even when the
    user has accounts on several of the provider's offerings. An offering with
    its own pool resolves elsewhere and therefore gets its own identity.

    Deleting a consumer marks the row released (``released_at``) once no other
    consumer still uses it. Released values are recycled automatically: a
    released row leaves the partial-unique active set, so its value is offered
    again on the next allocation from the same pool and namespace. A released row
    with ``recyclable=False`` is withheld from that recycling — the retrofit and
    the re-point action set it, because the value is still present on the
    provider's filesystem until an operator has reconciled it. Released rows are
    retained as an audit trail.
    """

    pool = models.ForeignKey(
        PosixIdPool, on_delete=models.CASCADE, related_name="identities"
    )
    uid = models.BigIntegerField(null=True, blank=True)
    gid = models.BigIntegerField(null=True, blank=True)
    # Principal: exactly one of user / (content_type, object_id) is set.
    user = models.ForeignKey(
        core_models.User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="posix_identities",
    )
    content_type = models.ForeignKey(
        ContentType, on_delete=models.CASCADE, related_name="+", null=True, blank=True
    )
    object_id = models.PositiveIntegerField(null=True, blank=True)
    consumer = GenericForeignKey("content_type", "object_id")
    # The offering that first triggered the allocation. Audit only: a user
    # identity is shared by every offering that resolves to the same pool, so
    # this must not be read as "the offering this identity belongs to" — and
    # deleting it must not take the row (and the reservation the other
    # offerings' accounts depend on) with it.
    offering = models.ForeignKey(
        "marketplace.Offering",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="posix_identities",
    )
    released_at = models.DateTimeField(null=True, blank=True)
    recyclable = models.BooleanField(default=True)

    class Meta:
        app_label = "marketplace"
        verbose_name = _("POSIX identity")
        verbose_name_plural = _("POSIX identities")
        ordering = ["pool", "uid", "gid", "id"]
        constraints = [
            UniqueConstraint(
                fields=["pool", "uid"],
                condition=Q(released_at__isnull=True, uid__isnull=False),
                name="marketplace_posixidentity_active_uid",
            ),
            UniqueConstraint(
                fields=["pool", "gid"],
                condition=Q(released_at__isnull=True, gid__isnull=False),
                name="marketplace_posixidentity_active_gid",
            ),
            # Per pool, like the user constraint: an offering that gains its own
            # pool must still be able to allocate for a robot account or group
            # that already holds a value in the provider's pool.
            UniqueConstraint(
                fields=["pool", "content_type", "object_id"],
                condition=Q(released_at__isnull=True, content_type__isnull=False),
                name="marketplace_posixidentity_active_consumer",
            ),
            # One identity per user per pool: this is what makes the value shared
            # across the offerings of a provider that resolve to the same pool.
            UniqueConstraint(
                fields=["pool", "user"],
                condition=Q(released_at__isnull=True, user__isnull=False),
                name="marketplace_posixidentity_active_user",
            ),
            models.CheckConstraint(
                name="marketplace_posixidentity_exactly_one_principal",
                condition=(
                    Q(
                        user__isnull=False,
                        content_type__isnull=True,
                        object_id__isnull=True,
                    )
                    | Q(
                        user__isnull=True,
                        content_type__isnull=False,
                        object_id__isnull=False,
                    )
                ),
            ),
        ]
        indexes = [
            Index(
                fields=["content_type", "object_id"],
                name="mp_posixidentity_consumer_idx",
            ),
            Index(fields=["pool", "uid"], name="mp_posixidentity_pool_uid_idx"),
            Index(fields=["pool", "gid"], name="mp_posixidentity_pool_gid_idx"),
            Index(fields=["user"], name="mp_posixidentity_user_idx"),
        ]

    def __str__(self):
        principal = self.user if self.user_id else self.consumer
        return f"POSIX identity uid={self.uid} gid={self.gid} ({principal})"

    @classmethod
    def get_url_name(cls):
        return "marketplace-posix-identity"


class ServiceProviderProjectGroup(
    core_models.UuidMixin,
    TimeStampedModel,
):
    """
    One POSIX group per project that uses a service provider's services.

    The provider-level counterpart of :class:`OfferingUserGroup`, as
    :class:`ServiceProviderAccount` is of :class:`OfferingUser`: a project with
    resources on several offerings of the provider still gets one group and one
    GID, which is what a shared directory needs.

    ``name`` is fixed at creation (derived from the project slug by default),
    so a later slug change does not rename a group that the directory and file
    ownership depend on. ``gid`` is a projection of the group's
    :class:`PosixIdentity` in the provider's pool, ``None`` while no pool can
    supply one. A group whose project no longer has resources at the provider
    is kept, and so is its GID: files may still carry it. Even a hard-deleted
    project leaves its group behind, with ``project`` cleared.
    """

    NAME_PATTERN = r"[a-z_][a-z0-9_-]{0,31}"
    NAME_MAX_LENGTH = 32

    service_provider = models.ForeignKey(
        "marketplace.ServiceProvider",
        on_delete=models.CASCADE,
        related_name="project_groups",
    )
    project = models.ForeignKey(
        structure_models.Project,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="provider_project_groups",
    )
    name = models.CharField(max_length=NAME_MAX_LENGTH)
    gid = models.BigIntegerField(null=True, blank=True)
    tracker = cast(FieldInstanceTracker, FieldTracker(fields=["name", "gid"]))

    class Meta:
        app_label = "marketplace"
        verbose_name = _("Service provider project group")
        ordering = ["name", "id"]
        unique_together = ("service_provider", "project")
        constraints = [
            # One name per directory; LDAP compares names case-insensitively.
            UniqueConstraint(
                "service_provider",
                Lower("name"),
                name="marketplace_spprojectgroup_unique_name",
            ),
        ]

    class Permissions:
        customer_path = "service_provider__customer"

    @classmethod
    def get_url_name(cls):
        return "marketplace-service-provider-project-group"

    def __str__(self):
        return f"{self.service_provider}: {self.name} ({self.gid})"
