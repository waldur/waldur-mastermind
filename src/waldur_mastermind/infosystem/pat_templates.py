"""The personal access token of an external DR service, and how a token
bound to an infosystem narrows the lists it reads."""

from django.db.models import Q

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import InfosystemRole
from waldur_core.permissions.pat_filtering import register_pat_filter
from waldur_core.permissions.pat_templates import PatTemplate, register

from . import models

DR_SERVICE_TEMPLATE_KEY = "dr_service"


def _ids(field, ids):
    return Q(**{f"{field}__in": ids}) if ids else None


def _any(*conditions):
    found = [condition for condition in conditions if condition is not None]
    if not found:
        return None
    result = found[0]
    for condition in found[1:]:
        result |= condition
    return result


def _environment_rule(prefix=""):
    # Mirrors get_scope_ancestors: an infosystem, its project and its
    # organization.
    def rule(ids):
        return _any(
            _ids(f"{prefix}id", ids.get("infosystem")),
            _ids(f"{prefix}project_id", ids.get("project")),
            _ids(f"{prefix}customer_id", ids.get("customer")),
        )

    return rule


def _environment_context(environment) -> str:
    return environment.customer.name


DR_SERVICE_TEMPLATE = PatTemplate(
    key=DR_SERVICE_TEMPLATE_KEY,
    name="DR service",
    description=(
        "Lets an external DR service claim the infosystem's DR operations, "
        "read their commands and report on them."
    ),
    required_scopes=(PermissionEnum.EXECUTE_DR_OPERATION,),
    # Which operations the service sees follows its role on the infosystem.
    role_permissions=(PermissionEnum.VIEW_INFOSYSTEM,),
    binding_targets={
        "infosystem": lambda: models.InfosystemEnvironment.objects.select_related(
            "customer"
        )
    },
    # A dedicated user holds the DR service role on the infosystem and
    # nothing else, so its token reaches that infosystem's DR queue alone.
    dedicated_user_role={"infosystem": lambda: InfosystemRole.DR_SERVICE},
    target_context={"infosystem": _environment_context},
)


def register_templates():
    register(DR_SERVICE_TEMPLATE)
    register_pat_filter(models.InfosystemEnvironment)(_environment_rule())
    register_pat_filter(models.DROperation)(_environment_rule("environment__"))
