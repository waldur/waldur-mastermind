from django.core.cache import cache

from waldur_core.core.utils import pwgen
from waldur_freeipa.settings_groups import FreeIPASettings

QUOTA_NAME = "freeipa_quota"

CACHE_KEY = "waldur_freeipa_syncing_groups"


def is_syncing():
    """
    This function checks if task is already running.
    """
    return cache.get(CACHE_KEY)


def renew_task_status():
    """
    This function sets lock with timeout. Lock is valid only for 1 minute.
    Then it should be renewed. Otherwise, lock is released.
    """
    cache.set(CACHE_KEY, True, 60)


def release_task_status():
    cache.set(CACHE_KEY, False)


def generate_username(username):
    # Prepend username suffix
    prefix = FreeIPASettings.load().username_prefix
    if prefix:
        username = f"{prefix}{username}"
    return username.lower()


def generate_safe_username(username):
    username = generate_username(username)
    # Maximum length for FreeIPA username is 32 chars
    if len(username) > 32:
        prefix_length = len(FreeIPASettings.load().username_prefix)
        username = generate_username(pwgen(32 - prefix_length))
    return username
