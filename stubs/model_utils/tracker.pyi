"""Type stub for django-model-utils FieldTracker descriptor.

django-model-utils types FieldInstanceTracker but does not type FieldTracker
as a descriptor returning FieldInstanceTracker on model instance access.
"""

from collections.abc import Iterable, Mapping
from types import TracebackType
from typing import Any, Self, overload

from django.db import models

class FieldsContext:
    def __enter__(self) -> Self: ...
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None: ...

class FieldInstanceTracker:
    instance: models.Model
    fields: Iterable[str]
    field_map: Mapping[str, str]
    saved_data: dict[str, Any]
    context: FieldsContext

    def __init__(
        self,
        instance: models.Model,
        fields: Iterable[str],
        field_map: Mapping[str, str],
    ) -> None: ...
    def __enter__(self) -> FieldsContext: ...
    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None: ...
    def __call__(self, *fields: str) -> FieldsContext: ...
    @property
    def deferred_fields(self) -> set[str]: ...
    def get_field_value(self, field: str) -> Any: ...
    def set_saved_fields(self, fields: Iterable[str] | None = None) -> None: ...
    def current(self, fields: Iterable[str] | None = None) -> dict[str, Any]: ...
    def has_changed(self, field: str) -> bool: ...
    def previous(self, field: str) -> Any: ...
    def changed(self) -> dict[str, Any]: ...

class FieldTracker:
    tracker_class: type[FieldInstanceTracker]
    fields: Iterable[str] | None

    def __init__(self, fields: Iterable[str] | None = None) -> None: ...
    @overload
    def __get__(self, instance: None, owner: type[Any]) -> Self: ...
    @overload
    def __get__(
        self, instance: Any, owner: type[Any] | None = None
    ) -> FieldInstanceTracker: ...
    def contribute_to_class(self, cls: type[models.Model], name: str) -> None: ...

class ModelInstanceTracker(FieldInstanceTracker): ...

class ModelTracker(FieldTracker):
    tracker_class: type[ModelInstanceTracker]
