from django.db import models


class RoleScopeType(models.TextChoices):
    CLUSTER = "cluster", "cluster"
    PROJECT = "project", "project"


class KeycloakUserGroupMembershipState(models.TextChoices):
    PENDING = "pending", "pending"
    ACTIVE = "active", "active"


class NodeRoles(models.TextChoices):
    AGENT = "agent", "agent"
    SERVER = "server", "server"


class TemplateQuestionTypes(models.TextChoices):
    BOOLEAN = "boolean"
    STRING = "string"
    ENUM = "enum"
    SECRET = "secret"


class CatalogScopeTypes(models.TextChoices):
    GLOBAL = "global"
    CLUSTER = "cluster"
    PROJECT = "project"
