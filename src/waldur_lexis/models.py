import logging

from django.db import models
from django.utils.translation import gettext_lazy as _
from django_fsm import FSMIntegerField, transition
from model_utils.models import TimeStampedModel

from waldur_core.core import models as core_models
from waldur_mastermind.marketplace.accounts import models as accounts_models

from . import backend, exceptions, structures
from .options import HeappePluginOptions, HeappeSecretOptions

logger = logging.getLogger(__name__)


def get_heappe_config(offering):
    options = HeappePluginOptions.of(offering)
    secrets = HeappeSecretOptions.of(offering)
    heappe_url = options.heappe_url
    if heappe_url is None:
        raise exceptions.HeappeConfigError(
            "Offering %s does not include heappe_url option" % offering
        )

    heappe_username = options.heappe_username
    if heappe_username is None:
        raise exceptions.HeappeConfigError(
            "Offering %s does not include heappe_username option" % offering
        )

    heappe_password = secrets.heappe_password
    if heappe_password is None:
        raise exceptions.HeappeConfigError(
            "Offering %s does not include heappe_password option" % offering
        )

    heappe_cluster_id = options.heappe_cluster_id
    if heappe_cluster_id is None:
        raise exceptions.HeappeConfigError(
            "Offering %s does not include heappe_cluster_id option" % offering
        )
    # The API stores the id as a string ("1") and legacy rows as an int (1);
    # HeappePluginOptions reads both as a string. HEAppE's ClusterId is a
    # number, as HeappeConfig declares, so send the int either way. Before the
    # typed options an API-stored id went out as the string. A value that is
    # not a number is passed on unchanged, as before.
    try:
        heappe_cluster_id = int(heappe_cluster_id)
    except ValueError:
        pass

    heappe_local_base_path = options.heappe_local_base_path
    if heappe_local_base_path is None:
        raise exceptions.HeappeConfigError(
            "Offering %s does not include heappe_local_base_path option" % offering
        )

    heappe_identifier = options.heappe_identifier

    heappe_cluster_password = secrets.heappe_cluster_password
    scratch_project_directory = options.scratch_project_directory
    project_permanent_directory = options.project_permanent_directory
    return structures.HeappeConfig(
        heappe_url=heappe_url,
        heappe_username=heappe_username,
        heappe_password=heappe_password,
        heappe_cluster_id=heappe_cluster_id,
        heappe_local_base_path=heappe_local_base_path,
        heappe_identifier=heappe_identifier,
        heappe_cluster_password=heappe_cluster_password,
        scratch_project_directory=scratch_project_directory,
        project_permanent_directory=project_permanent_directory,
    )


class LexisLink(core_models.UuidMixin, core_models.ErrorMessageMixin, TimeStampedModel):
    class States:
        PENDING = 1
        EXECUTING = 2
        OK = 3
        ERRED = 4

        CHOICES = (
            (PENDING, "pending"),
            (EXECUTING, "executing"),
            (OK, "OK"),
            (ERRED, "erred"),
        )

    robot_account = models.OneToOneField(
        to=accounts_models.RobotAccount,
        on_delete=models.CASCADE,
        related_name="lexis_link",
    )
    state = FSMIntegerField(default=States.PENDING, choices=States.CHOICES)
    heappe_project_id = models.PositiveIntegerField(blank=True, null=True)

    class Meta:
        verbose_name = _("Lexis Link")
        ordering = ["created", "id"]

    @transition(
        field=state, source=[States.PENDING, States.ERRED], target=States.EXECUTING
    )
    def set_state_executing(self):
        pass

    @transition(field=state, source=States.EXECUTING, target=States.OK)
    def set_ok(self):
        pass

    @transition(field=state, source="*", target=States.ERRED)
    def set_erred(self):
        pass

    def get_backend(self):
        try:
            heappe_config = get_heappe_config(self.robot_account.resource.offering)
            heappe_backend = backend.HeappeBackend(heappe_config)
            return heappe_backend
        except exceptions.HeappeConfigError as exc:
            logger.exception(exc)
            self.error_message = str(exc)
            self.set_erred()
            self.save(update_fields=["error_message", "state"])

    def __str__(self) -> str:
        return f"Lexis link {self.robot_account.username} <-> {self.robot_account.resource.name} ({self.get_state_display()})"
