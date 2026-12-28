from enum import StrEnum

import django_filters
from django.db import models
from django.db.models import TextChoices
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers


class Statuses(models.TextChoices):
    PENDING = "pending", _("Pending")
    ACCEPTED = "accepted", _("Accepted")
    REJECTED = "rejected", _("Rejected")


KINDS = (("a", "A"), ("b", "B"))
KIND_KEYS = ("a", "b")


# ok: plain-choices-class
class Colors(TextChoices):
    RED = "red", "Red"


# ok: plain-choices-class
class Transports(StrEnum):
    HTTP = "http"


# ruleid: plain-choices-class
class PlainStatuses:
    PENDING = "pending"

    CHOICES = ((PENDING, "Pending"),)


# ruleid: plain-choices-class
class AnnotatedStatuses:
    PENDING = "pending"

    CHOICES: tuple = ((PENDING, "Pending"),)
    ENDED = frozenset({PENDING})


class Order(models.Model):
    # ruleid: plain-choices-class
    class States:
        NEW = 1

        CHOICES = ((NEW, "New"),)

    # ok: literal-choices
    status = models.CharField(max_length=10, choices=Statuses.choices)
    # ruleid: literal-choices
    kind = models.CharField(max_length=10, choices=[("a", "A"), ("b", "B")])
    # ruleid: literal-choices
    state = models.IntegerField(choices=((1, "New"), (2, "Done")), default=1)


class OrderSerializer(serializers.Serializer):
    # ruleid: literal-choices
    kind = serializers.ChoiceField(choices=["a", "b"])
    # ruleid: literal-choices
    size = serializers.ChoiceField(
        choices=[
            # The smallest first.
            ("s", _("Small")),
            ("l", _("Large")),
        ],
        required=False,
    )
    # ruleid: literal-choices
    mixed = serializers.ChoiceField(choices=[Statuses.PENDING, ("other", "Other")])
    # ok: literal-choices
    decision = serializers.ChoiceField(choices=[Statuses.ACCEPTED, Statuses.REJECTED])
    # ok: literal-choices
    labelled = serializers.ChoiceField(
        choices=[(Statuses.ACCEPTED, _("Accept")), (Statuses.REJECTED, _("Reject"))]
    )
    # ok: literal-choices
    computed = serializers.ChoiceField(choices=[(s, s) for s in Statuses.values])
    # ok: literal-choices
    dynamic = serializers.ChoiceField(choices=[])
    # ruleid: named-choices
    named = serializers.ChoiceField(choices=KINDS, required=False)
    # ruleid: named-choices
    named_in_a_module = serializers.ChoiceField(choices=constants.KINDS)
    # ruleid: named-choices
    named_in_a_class = serializers.ChoiceField(choices=models.Order.KINDS)
    # ruleid: named-choices
    wrapped = serializers.ChoiceField(choices=list(KIND_KEYS))
    # ok: named-choices
    from_enum = serializers.ChoiceField(choices=Statuses.choices)
    # ok: named-choices
    from_enum_in_a_module = serializers.ChoiceField(choices=enums.Statuses.choices)
    # ok: named-choices
    values = serializers.ChoiceField(choices=Statuses.values)
    # ok: named-choices
    subset = serializers.ChoiceField(
        choices=[c for c in Statuses.choices if c[0] in KIND_KEYS]
    )


class OrderFilter(django_filters.FilterSet):
    # ruleid: literal-choices
    kind = django_filters.ChoiceFilter(choices=(("a", "A"),), label="Kind")
    # ok: literal-choices
    status = django_filters.MultipleChoiceFilter(choices=Statuses.choices)


def add_arguments(parser):
    # ok: literal-choices
    parser.add_argument("--format", choices=["json", "yaml"])
    # ok: named-choices
    parser.add_argument("--kind", choices=KIND_KEYS)
