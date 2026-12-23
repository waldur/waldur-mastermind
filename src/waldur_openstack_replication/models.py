from typing import Any, cast

from django.db import models
from model_utils import FieldTracker
from model_utils.models import TimeStampedModel
from model_utils.tracker import FieldInstanceTracker

from waldur_core.core.fields import JSONField
from waldur_core.core.models import StateMixin, User, UuidMixin
from waldur_mastermind.marketplace.resources.models import Resource


def build_migration_query(user):
    return models.Q(created_by=user)


class Migration(TimeStampedModel, StateMixin, UuidMixin):
    class Permissions:
        build_query = build_migration_query

    created_by = models.ForeignKey(to=User, related_name="+", on_delete=models.CASCADE)
    src_resource = models.ForeignKey(
        to=Resource, related_name="+", on_delete=models.CASCADE
    )
    dst_resource = models.ForeignKey(
        to=Resource, related_name="+", on_delete=models.CASCADE
    )
    # The API stores an empty dict when none are given.
    mappings = cast(dict[str, Any], JSONField(null=True, blank=True))
    tracker = cast(FieldInstanceTracker, FieldTracker())
