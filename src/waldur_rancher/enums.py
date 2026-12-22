from typing import Final, Literal

RANCHER_TEMPLATE_QUESTION_TYPE = ["boolean", "string", "enum", "secret"]

NodeRoleType = Literal["agent", "server"]

CatalogScopeType = Literal["global", "cluster", "project"]

CatalogScopeTypeChoices = ["global", "cluster", "project"]


AGENT_ROLE = "agent"

SERVER_ROLE = "server"

ROLE_CHOICES = ((AGENT_ROLE, AGENT_ROLE), (SERVER_ROLE, SERVER_ROLE))


class RoleScopeType:
    CLUSTER: Final = "cluster"
    PROJECT: Final = "project"

    CHOICES = [
        (CLUSTER, "cluster"),
        (PROJECT, "project"),
    ]


class KeycloakUserGroupMembershipState:
    PENDING = "pending"
    ACTIVE = "active"

    CHOICES = (
        (PENDING, "pending"),
        (ACTIVE, "active"),
    )
