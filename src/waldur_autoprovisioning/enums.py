from django.db import models


class ProjectActions(models.TextChoices):
    """What a rule would do about the project of a matching user."""

    CREATE = "create"
    EXISTING = "existing"
    NOT_RECREATED = "not_recreated"
