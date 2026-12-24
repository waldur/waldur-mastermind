from typing import Literal

from django.db import models

RANCHER_TEMPLATE_QUESTION_TYPE = ["boolean", "string", "enum", "secret"]

NodeRoleType = Literal["agent", "server"]

CatalogScopeType = Literal["global", "cluster", "project"]

CatalogScopeTypeChoices = ["global", "cluster", "project"]


AGENT_ROLE = "agent"

SERVER_ROLE = "server"

ROLE_CHOICES = ((AGENT_ROLE, AGENT_ROLE), (SERVER_ROLE, SERVER_ROLE))


class RoleScopeType(models.TextChoices):
    CLUSTER = "cluster", "cluster"
    PROJECT = "project", "project"


class KeycloakUserGroupMembershipState(models.TextChoices):
    PENDING = "pending", "pending"
    ACTIVE = "active", "active"
