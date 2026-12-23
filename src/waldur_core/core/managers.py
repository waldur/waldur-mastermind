from datetime import timedelta
from typing import TYPE_CHECKING, Any

from django.contrib.auth.models import UserManager
from django.contrib.contenttypes.models import ContentType
from django.db.models import F, Q
from django.db.models.functions import Now
from rest_framework.authtoken import models as authtoken_models

if TYPE_CHECKING:

    class _ManagerHost:
        """The methods of the manager that GenericKeyMixin is mixed into."""

        def filter(self, *args, **kwargs) -> Any: ...
        def get(self, *args, **kwargs) -> Any: ...
        def get_or_create(self, *args, **kwargs) -> Any: ...
else:
    _ManagerHost = object


class GenericKeyMixin(_ManagerHost):
    """
    Filtering by generic key field

    Support filtering by:
     - generic key directly: <generic_key_name>=<value>
     - is generic key null: <generic_key_name>__isnull=True|False
    """

    def __init__(
        self,
        generic_key_field="scope",
        object_id_field="object_id",
        content_type_field="content_type",
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.generic_key_field = generic_key_field
        self.object_id_field = object_id_field
        self.content_type_field = content_type_field

    def _preprocess_kwargs(self, initial_kwargs):
        """Replace generic key related attribute with filters by object_id and content_type fields"""
        kwargs = initial_kwargs.copy()
        generic_key_related_kwargs = self._get_generic_key_related_kwargs(
            initial_kwargs
        )
        for key, value in generic_key_related_kwargs.items():
            # delete old kwarg that was related to generic key
            del kwargs[key]
            try:
                suffix = key.split("__")[1]
            except IndexError:
                suffix = None
            # add new kwargs that related to object_id and content_type fields
            new_kwargs = self._get_filter_object_id_and_content_type_filter_kwargs(
                value, suffix
            )
            kwargs.update(new_kwargs)

        return kwargs

    def _get_generic_key_related_kwargs(self, initial_kwargs):
        # Skip fields like scope_customer
        return {
            key: value
            for key, value in initial_kwargs.items()
            if key.startswith(self.generic_key_field + "__")
            or key == self.generic_key_field
        }

    def _get_filter_object_id_and_content_type_filter_kwargs(
        self, generic_key_value, suffix=None
    ):
        kwargs = {}
        if suffix is None:
            kwargs[self.object_id_field] = generic_key_value.id
            generic_key_content_type = ContentType.objects.get_for_model(
                generic_key_value
            )
            kwargs[self.content_type_field] = generic_key_content_type
        elif suffix == "in":
            kwargs[self.object_id_field + "__in"] = [
                obj.id for obj in generic_key_value
            ]
            content_type = (
                ContentType.objects.get_for_model(generic_key_value[0])
                if generic_key_value
                else None
            )
            kwargs[self.content_type_field] = content_type
        elif suffix == "isnull":
            kwargs[self.object_id_field + "__isnull"] = generic_key_value
            kwargs[self.content_type_field + "__isnull"] = generic_key_value
        return kwargs

    def filter(self, *args, **kwargs):
        kwargs = self._preprocess_kwargs(kwargs)
        return super().filter(*args, **kwargs)

    def get(self, *args, **kwargs):
        kwargs = self._preprocess_kwargs(kwargs)
        return super().get(*args, **kwargs)

    def get_or_create(self, *args, **kwargs):
        kwargs = self._preprocess_kwargs(kwargs)
        return super().get_or_create(*args, **kwargs)


class UserActiveManager(UserManager):
    def get_queryset(self):
        return super().get_queryset().filter(is_active=True)


def get_active_tokens():
    # Get tokens that are either:
    # 1. Within their lifetime (created + token_lifetime > now)
    # 2. Have no lifetime limit (token_lifetime is NULL)
    return (
        authtoken_models.Token.objects.filter(
            Q(created__gte=Now() - F("user__token_lifetime") * timedelta(seconds=1))
            | Q(user__token_lifetime__isnull=True)
        )
        .select_related("user")
        .order_by("-created", "key")
    )
