from django.utils.translation import gettext_lazy as _

FEATURE = "infosystem.enabled"
# The features of the modules, each working only while FEATURE is enabled too.
RESILIENCE = "infosystem.resilience"
COST_ESTIMATION = "infosystem.cost_estimation"
DISASTER_RECOVERY = "infosystem.disaster_recovery"
MODULES = (RESILIENCE, COST_ESTIMATION, DISASTER_RECOVERY)
# Deployment-wide: the portal shows no prices to anyone but staff and support.
# It switches the cost estimation off.
CONCEAL_PRICES = "marketplace.conceal_prices"


class InfosystemStates:
    DRAFT = "draft"
    ACTIVE = "active"
    RETIRED = "retired"

    CHOICES = (
        (DRAFT, _("Draft")),
        (ACTIVE, _("Active")),
        (RETIRED, _("Retired")),
    )


class ComponentRoles:
    """One vocabulary for every aspect of an infosystem."""

    DATABASE = "database"
    APPLICATION = "application"
    WEB = "web"
    # The way in: a bastion, a jump host, a VPN gateway.
    ACCESS = "access"
    CACHE = "cache"
    QUEUE = "queue"
    LOAD_BALANCER = "load-balancer"
    MONITORING = "monitoring"
    OTHER = "other"

    CHOICES = (
        (DATABASE, _("Database")),
        (APPLICATION, _("Application")),
        (WEB, _("Web")),
        (ACCESS, _("Access")),
        (CACHE, _("Cache")),
        (QUEUE, _("Queue")),
        (LOAD_BALANCER, _("Load balancer")),
        (MONITORING, _("Monitoring")),
        (OTHER, _("Other")),
    )


class ComponentKinds:
    # Backed by resources in Waldur, found by a selector or bound by hand.
    BOUND = "bound"
    # Outside Waldur: described by declared values only.
    EXTERNAL = "external"
    # Not ordered yet: priced from its intended plan.
    PLANNED = "planned"

    CHOICES = (
        (BOUND, _("Bound")),
        (EXTERNAL, _("External")),
        (PLANNED, _("Planned")),
    )


class SelectorTypes:
    RESOURCE = "resource"
    MANUAL = "manual"

    CHOICES = (RESOURCE, MANUAL)


class BindingOrigins:
    SELECTOR = "selector"
    MANUAL = "manual"

    CHOICES = (
        (SELECTOR, _("Selector")),
        (MANUAL, _("Manual")),
    )
