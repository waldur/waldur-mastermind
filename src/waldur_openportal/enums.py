from django.db import models


class MembershipSyncModes(models.TextChoices):
    """How a user an OpenPortal award lists as a member joins the project."""

    INVITATION = "invitation", "Invite the user and wait for them to accept"
    DIRECT = "direct", "Add the user to the project immediately"
