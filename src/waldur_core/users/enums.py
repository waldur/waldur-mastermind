from django.db import models


class ScimMatchAttributes(models.TextChoices):
    """User fields an inbound SCIM user may be matched by.

    Only attributes that identify a person. Names or titles would link strangers.
    """

    USERNAME = "username", "Username"
    EMAIL = "email", "Email"
    CIVIL_NUMBER = "civil_number", "Civil number"


class InvitationState(models.TextChoices):
    PENDING_PROJECT = "project", "Pending project"
    REQUESTED = "requested", "Requested"
    REJECTED = "rejected", "Rejected"
    PENDING = "pending", "Pending"
    ACCEPTED = "accepted", "Accepted"
    CANCELED = "canceled", "Canceled"
    EXPIRED = "expired", "Expired"


class MicroAppModes(models.TextChoices):
    """Who a deployed micro-app is offered to."""

    OFF = "off", "Off"
    ALL = "all", "Everyone"
    AUDIENCE = "audience", "Selected users"
