import logging

from celery import shared_task
from django.core.exceptions import ObjectDoesNotExist
from python_freeipa import exceptions as freeipa_exceptions

from waldur_core.core import utils as core_utils
from waldur_freeipa.settings_groups import FreeIPASettings

from . import models, utils
from .backend import FreeIPABackend

logger = logging.getLogger(__name__)


def schedule_sync():
    """
    This function calls task only if it is not already running.
    The goal is to avoid race conditions during concurrent task execution.
    """
    if utils.is_syncing():
        logger.debug(
            "Skipping FreeIPA synchronization because synchronization is already in progress."
        )
        return

    freeipa_settings = FreeIPASettings.load()
    if not freeipa_settings.enabled:
        logger.debug("Skipping FreeIPA synchronization because plugin is disabled.")
        return

    if not freeipa_settings.group_synchronization_enabled:
        logger.debug(
            "Skipping FreeIPA group synchronization because this feature is disabled."
        )
        return

    utils.renew_task_status()
    _sync_groups.apply_async(countdown=10)


@shared_task(name="waldur_freeipa.sync_groups")
def sync_groups():
    """
    This task is used by Celery beat in order to periodically
    schedule FreeIPA group synchronization.
    """
    if not FreeIPASettings.load().enabled:
        return

    schedule_sync()


@shared_task()
def _sync_groups():
    """
    This task actually calls backend. It is called asynchronously
    either by signal handler or Celery beat schedule.
    """
    FreeIPABackend().synchronize_groups()


def schedule_sync_names():
    sync_names.apply_async(countdown=10)


@shared_task(name="waldur_freeipa.sync_names")
def sync_names():
    """Synchronize user names between Waldur and FreeIPA backend."""
    if not FreeIPASettings.load().enabled:
        return

    FreeIPABackend().synchronize_names()


@shared_task()
def update_user(profile_serialized):
    FreeIPABackend().update_user(core_utils.deserialize_instance(profile_serialized))


def schedule_sync_gecos():
    _sync_gecos.apply_async(countdown=10)


@shared_task()
def _sync_gecos():
    FreeIPABackend().synchronize_gecos()


@shared_task(name="waldur_freeipa.sync_profile_ssh_keys")
def sync_profile_ssh_keys(profile_id):
    try:
        profile = models.Profile.objects.get(id=profile_id)
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping SSH key synchronization because FreeIPA profile has been deleted. "
            "Profile ID: %s",
            profile_id,
        )
        return

    try:
        FreeIPABackend().update_ssh_keys(profile)
    except freeipa_exceptions.NotFound:
        logger.warning(
            "Skipping SSH key synchronization because "
            "FreeIPA profile has been removed on backend. "
            "Profile ID: %s",
            profile.id,
        )
        return


@shared_task()
def user_enable(profile_serialized):
    FreeIPABackend().user_enable(core_utils.deserialize_instance(profile_serialized))


@shared_task()
def user_disable(profile_serialized):
    FreeIPABackend().user_disable(core_utils.deserialize_instance(profile_serialized))
