import logging

from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.enums import RobotAccountStates

from . import executors, models

logger = logging.getLogger(__name__)


def request_ssh_key_for_heappe_robot_account(
    sender, instance: accounts_models.RobotAccount, created=False, **kwargs
):
    """Request an SSH key for a HEAppE robot account."""
    if created:
        return

    if not instance.type.startswith("hl"):
        return

    # This should only process if RobotAccount gets the OK state
    if instance.state != RobotAccountStates.OK:
        return

    try:
        # A reverse relation, which ty does not infer.
        lexis_link = instance.lexis_link  # ty: ignore[missing-attribute]
    except models.LexisLink.DoesNotExist:
        logger.info(
            "The robot account %s doesn't have a related lexis link, skipping ssh key request",
            instance,
        )
        return

    # if a linked Lexis link exists and it has the PENDING state, only then we should start LexisLink processing
    if lexis_link.state != models.LexisLink.States.PENDING:
        logger.info(
            "The lexis link %s is not in PENDING state, skipping ssh key request",
            lexis_link,
        )
        return

    if instance.username == "":
        logger.error("The username of the robot account %s is empty", instance)
        return

    if instance.resource.backend_id in [None, ""]:
        logger.error(
            "The backend_id of resource %s is empty, skipping ssh key request",
            instance.resource,
        )
        return

    logger.info("Requesting SSH key for %s", lexis_link)
    lexis_link.set_state_executing()
    lexis_link.save()

    executors.SshKeyCreateExecutor().execute(lexis_link)
