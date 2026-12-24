import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass

from django.db import models
from django.test import SimpleTestCase

from waldur_core.core.typed_options import (
    EMPTY_MAPPING,
    coerce_value,
    get_field_metadata,
    is_field_redacted_in_repr,
    option,
    serializer_from_options,
)


class Color(models.TextChoices):
    RED = "red", "Red"
    BLUE = "blue", "Blue"


@dataclass(frozen=True)
class SampleOptions:
    attempts: int = option(default=3, min_value=1, max_value=5, help_text="Attempts")
    enabled: bool = option(default=False)
    color: Color = option(default=Color.RED)
    tags: tuple[str, ...] = option(default=())
    labels: Mapping[str, str] = option(default=EMPTY_MAPPING)
    token: str = option(default="", allow_blank=True, redact_in_repr=True)


class TypedOptionsTest(SimpleTestCase):
    """The helpers work for any frozen dataclass, without a base class."""

    def coerce(self, name, value):
        hints = {f.name: hint for f, hint, _ in get_field_metadata(SampleOptions)}
        return coerce_value(hints[name], value)

    def test_stored_values_of_the_declared_type_are_accepted(self):
        self.assertEqual(self.coerce("attempts", 2), (2, True))
        self.assertEqual(self.coerce("color", "blue"), (Color.BLUE, True))
        self.assertEqual(self.coerce("tags", ["a", "b"]), (("a", "b"), True))

    def test_stored_values_of_another_type_are_reported(self):
        for name, value in (
            ("attempts", "2"),
            ("attempts", True),
            ("enabled", "false"),
            ("color", "green"),
            ("tags", "a"),
        ):
            with self.subTest(name=name, value=value):
                self.assertEqual(self.coerce(name, value), (None, False))

    def test_a_stored_mapping_cannot_be_changed_through_the_value_read(self):
        stored = {"a": "b"}
        value, ok = self.coerce("labels", stored)
        self.assertTrue(ok)
        with self.assertRaises(TypeError):
            value["a"] = "c"
        self.assertEqual(stored, {"a": "b"})

    def test_limits_are_applied_by_the_derived_serializer(self):
        serializer_class = serializer_from_options(SampleOptions)
        self.assertTrue(serializer_class(data={"attempts": 5}).is_valid())
        for data in ({"attempts": 0}, {"attempts": 6}, {"color": "green"}):
            with self.subTest(data=data):
                serializer = serializer_class(data=data)
                self.assertFalse(serializer.is_valid())
                self.assertEqual(set(serializer.errors), set(data))

    def test_fields_to_redact_are_marked(self):
        redacted = {
            f.name
            for f in dataclasses.fields(SampleOptions)
            if is_field_redacted_in_repr(f)
        }
        self.assertEqual(redacted, {"token"})

    def test_only_dataclasses_have_serializers(self):
        with self.assertRaises(TypeError):
            serializer_from_options(dict)
