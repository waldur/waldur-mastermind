"""The infosystem templates shipped with the code.

Each names its functions by the titles a category commonly has on a portal;
the first category found by one of them is taken, and staff pick another
in the template where none matches. Sizing is in category component types:
``vcpu`` (cores), ``ram`` (GB) and ``storage`` (GB). An offering is matched
to them through its components' links to the category's components, or by
the same type.
"""

from typing import Any

from django.db import transaction
from django.utils.translation import gettext_lazy as _

from waldur_mastermind.marketplace.catalog import models as catalog_models

from . import enums, models

COMPUTE = ("Virtual machines", "Secure Compute", "Compute", "Private Cloud")
DATABASES = ("Managed databases", "Databases")
STORAGE = ("Object storage", "Encrypted Storage", "Storage")
CONTAINERS = ("Kubernetes", "Secure Container Orchestration", "Containers")

R = enums.ComponentRoles
D = enums.DependencyTypes

LIBRARY: list[dict[str, Any]] = [
    {
        "key": "three-tier-web",
        "name": "Three-tier web application",
        "description": (
            "A public web service: load balancers in front of an application "
            "tier, a managed database and object storage for files."
        ),
        "components": [
            {
                "name": "load balancer",
                "role": R.LOAD_BALANCER,
                "categories": COMPUTE,
                "sizing": {"vcpu": 2, "ram": 4, "storage": 20},
                "count": 2,
                "required_count": 1,
                "entry_point": True,
            },
            {
                "name": "application",
                "role": R.APPLICATION,
                "categories": COMPUTE,
                "sizing": {"vcpu": 4, "ram": 8, "storage": 50},
                "count": 3,
                "required_count": 2,
            },
            {
                "name": "database",
                "role": R.DATABASE,
                "categories": DATABASES,
                "sizing": {"vcpu": 4, "ram": 16, "storage": 200},
            },
            {
                "name": "files",
                "role": R.OTHER,
                "categories": STORAGE,
                "sizing": {"storage": 500},
                "critical": False,
            },
        ],
        "dependencies": [
            ("load balancer", "application", D.DEPENDS_ON, 8080, "tcp"),
            ("application", "database", D.DEPENDS_ON, 5432, "tcp"),
            ("application", "files", D.CONNECTS_TO, 443, "tcp"),
        ],
    },
    {
        "key": "container-platform",
        "name": "Container platform with a managed database",
        "description": (
            "Services run on a Kubernetes cluster, with a replicated managed "
            "database and object storage beside it."
        ),
        "components": [
            {
                "name": "cluster",
                "role": R.APPLICATION,
                "categories": CONTAINERS,
                "sizing": {"vcpu": 16, "ram": 64, "storage": 500},
                "entry_point": True,
            },
            {
                "name": "database",
                "role": R.DATABASE,
                "categories": DATABASES,
                "sizing": {"vcpu": 8, "ram": 32, "storage": 500},
                "count": 2,
                "required_count": 1,
            },
            {
                "name": "storage",
                "role": R.OTHER,
                "categories": STORAGE,
                "sizing": {"storage": 1000},
                "critical": False,
            },
        ],
        "dependencies": [
            ("cluster", "database", D.DEPENDS_ON, 5432, "tcp"),
            ("cluster", "storage", D.CONNECTS_TO, 443, "tcp"),
        ],
    },
    {
        "key": "internal-application",
        "name": "Internal business application",
        "description": (
            "A small application for staff: one application server and a "
            "managed database."
        ),
        "components": [
            {
                "name": "application",
                "role": R.APPLICATION,
                "categories": COMPUTE,
                "sizing": {"vcpu": 2, "ram": 8, "storage": 100},
                "entry_point": True,
            },
            {
                "name": "database",
                "role": R.DATABASE,
                "categories": DATABASES,
                "sizing": {"vcpu": 2, "ram": 8, "storage": 100},
            },
        ],
        "dependencies": [
            ("application", "database", D.DEPENDS_ON, 5432, "tcp"),
        ],
    },
    {
        "key": "document-archive",
        "name": "Document archive",
        "description": (
            "Long-term storage of documents behind a pair of application "
            "servers, with a database for the index."
        ),
        "components": [
            {
                "name": "application",
                "role": R.APPLICATION,
                "categories": COMPUTE,
                "sizing": {"vcpu": 2, "ram": 4, "storage": 50},
                "count": 2,
                "required_count": 1,
                "entry_point": True,
            },
            {
                "name": "index",
                "role": R.DATABASE,
                "categories": DATABASES,
                "sizing": {"vcpu": 2, "ram": 8, "storage": 100},
            },
            {
                "name": "archive",
                "role": R.OTHER,
                "categories": STORAGE,
                "sizing": {"storage": 5000},
            },
        ],
        "dependencies": [
            ("application", "index", D.DEPENDS_ON, 5432, "tcp"),
            ("application", "archive", D.DEPENDS_ON, 443, "tcp"),
        ],
    },
]


def _category(titles):
    for title in titles:
        category = catalog_models.Category.objects.filter(title__iexact=title).first()
        if category is not None:
            return category
    return None


# The runtime platforms a template's compute functions can be priced on, in
# the order they are offered. Each is the first category found by one of its
# titles; a template's functions in any platform's category move to the one
# chosen, while databases, storage and the rest keep their own.
PLATFORMS = [
    {
        "key": "kubernetes",
        "name": _("Kubernetes"),
        "description": _(
            "Containers on a managed Kubernetes cluster: each function gets "
            "CPU, memory and storage in the cluster."
        ),
        "categories": CONTAINERS,
    },
    {
        "key": "virtual-machines",
        "name": _("Virtual machines"),
        "description": _("Each function runs on virtual machines of its own size."),
        "categories": COMPUTE,
    },
]

# Categories of the services an infosystem is ordered with besides its
# infrastructure: support, consulting, key management, data exchange.
SERVICES = (
    "Support",
    "Consultancy",
    "Professional services",
    "Hardware security modules",
    "Security services",
    "Data exchange",
)


def platforms() -> list[dict]:
    """The platforms this portal has a category for, with it."""
    found = []
    seen = set()
    for entry in PLATFORMS:
        category = _category(entry["categories"])
        if category is None or category.pk in seen:
            continue
        seen.add(category.pk)
        found.append({**entry, "category": category})
    return found


def service_categories() -> list:
    """The categories of services this portal has, by the titles above."""
    titles = [title.lower() for title in SERVICES]
    categories = [
        category
        for category in catalog_models.Category.objects.all()
        if category.title.lower() in titles
    ]
    return sorted(categories, key=lambda c: titles.index(c.title.lower()))


@transaction.atomic
def load(publish=True, keys=None) -> list[tuple[models.InfosystemTemplate, bool]]:
    """Create the shipped templates that are missing, or only those of
    ``keys``. A template already loaded is left as staff edited it."""
    unknown = set(keys or ()) - {entry["key"] for entry in LIBRARY}
    if unknown:
        raise ValueError(f"No shipped template {', '.join(sorted(unknown))}.")
    loaded = []
    for entry in LIBRARY:
        if keys is not None and entry["key"] not in keys:
            continue
        template, created = models.InfosystemTemplate.objects.get_or_create(
            key=entry["key"],
            defaults={
                "name": entry["name"],
                "description": entry["description"],
                "state": enums.TemplateStates.PUBLISHED
                if publish
                else enums.TemplateStates.DRAFT,
            },
        )
        if created:
            by_name = {}
            for data in entry["components"]:
                data = dict(data)
                categories = data.pop("categories")
                by_name[data["name"]] = models.TemplateComponent.objects.create(
                    template=template, category=_category(categories), **data
                )
            for source, target, kind, port, protocol in entry["dependencies"]:
                models.TemplateDependency.objects.create(
                    template=template,
                    from_component=by_name[source],
                    to_component=by_name[target],
                    type=kind,
                    port=port,
                    protocol=protocol,
                )
        loaded.append((template, created))
    return loaded
