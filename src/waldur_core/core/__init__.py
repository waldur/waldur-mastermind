from __future__ import annotations

import inspect
from collections.abc import Sequence
from importlib.metadata import entry_points
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from waldur_core.configuration.groups import SettingsGroup


class WaldurExtension:
    """Base class for Waldur extensions"""

    class Settings:
        """Defines extra django settings"""

        pass

    @staticmethod
    def update_settings(settings):
        pass

    @staticmethod
    def django_app():
        """Returns a django application name which will be added to INSTALLED_APPS"""
        raise NotImplementedError

    @staticmethod
    def django_urls():
        """Returns a list of django URL in urlpatterns format"""
        return []

    @staticmethod
    def rest_urls():
        """Returns a function which register URLs in REST API"""
        return lambda router: NotImplemented

    @staticmethod
    def celery_tasks():
        """Returns a dictionary with celery tasks which will be added to CELERY_BEAT_SCHEDULE"""
        return dict()

    @staticmethod
    def settings_groups() -> Sequence[type[SettingsGroup]]:
        """Returns the groups of runtime settings that the extension declares, see
        waldur_core.configuration.groups. Called while Django settings load, so the
        modules it imports must not import models."""
        return ()

    @staticmethod
    def get_cleanup_executor():
        """Returns a Celery task to cleanup project resources"""
        pass

    @staticmethod
    def is_assembly():
        """Return True if plugin is assembly and should be installed last"""
        return False

    @classmethod
    def get_extensions(cls):
        yield from cls._get_extensions()

    @classmethod
    def _get_extensions(cls):
        """Get a list of available extensions"""
        assemblies = []
        for waldur_extension in entry_points(group="waldur_extensions"):
            extension_module = waldur_extension.load()
            if inspect.isclass(extension_module) and issubclass(extension_module, cls):
                if not extension_module.is_assembly():
                    yield extension_module
                else:
                    assemblies.append(extension_module)
        yield from assemblies

    @classmethod
    def is_installed(cls, extension):
        for ext in cls.get_extensions():
            if extension == ext.django_app():
                return True
        return False

    @staticmethod
    def get_public_settings():
        """Return extension public settings
        :return: list"""
        return []

    @staticmethod
    def get_dynamic_settings():
        """Return extension public dynamic settings
        :return: dict"""
        return {}
