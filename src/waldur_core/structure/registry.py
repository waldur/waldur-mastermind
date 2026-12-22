from functools import lru_cache

from django.apps import apps

from waldur_core.structure.exceptions import ServiceBackendNotImplemented


def get_resource_type(model) -> str:
    return f"{get_service_type(model)}.{model._meta.object_name}"


def get_service_type(model):
    try:
        return model.get_service_name()
    except AttributeError:
        pass
    app_config = apps.get_containing_app_config(model.__module__)
    return getattr(app_config, "service_name", None)


class SupportedServices:
    @classmethod
    def get_filter_mapping(cls):
        return {name: code for code, name in cls.get_choices()}

    _registry = {}
    _options_serializers = {}

    @classmethod
    def register_backend(cls, backend_class, options_serializer):
        """Register the backend of a service type.

        ``options_serializer`` is the ``ServiceOptionsSerializer`` subclass that
        validates the service settings of this type and names their secrets.
        """
        key = get_service_type(backend_class)
        cls._registry[key] = backend_class
        cls._options_serializers[key] = options_serializer

    @classmethod
    def get_service_backend(cls, key):
        if not isinstance(key, str):
            key = get_service_type(key)
        try:
            return cls._registry[key]
        except KeyError:
            raise ServiceBackendNotImplemented

    @classmethod
    def get_options_serializer(cls, service_type):
        try:
            return cls._options_serializers[service_type]
        except KeyError:
            raise ServiceBackendNotImplemented

    @classmethod
    def get_options_serializers(cls):
        """The options serializer of every registered service type."""
        return dict(cls._options_serializers)

    @classmethod
    @lru_cache(maxsize=1)
    def get_choices(cls):
        items = [(code, code) for code in cls._registry.keys()]
        return sorted(items)

    @classmethod
    def has_service_type(cls, service_type):
        return service_type in cls._registry
